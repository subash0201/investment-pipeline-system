"""Import the portfolio catalogue from the old PHP/MySQL site (NDE Invest, jtech.com.np).

The PHP site keeps every portfolio in one MySQL table, investment_portfolio_tbl, as two
JSON documents per row: a short catalogue record and a long details record. Export that
table from phpMyAdmin (Export → Custom → Format: JSON or CSV) and run:

    python manage.py import_nde_export investment_portfolio_tbl.json --dry-run
    python manage.py import_nde_export investment_portfolio_tbl.json --owner admin@example.org

Both phpMyAdmin's JSON export (the whole database or just the table) and a CSV export
with a header row are accepted. The export is only read; nothing is written back to MySQL.

What is carried over, per row:
    collection        worked out the same way the PHP site does it (sdg_intervention,
                      sdg_indicator, nap, sovereign, draft, member)
    name, description, reference (investment_code), sector, category
                      (for sovereign portfolios the category is the layer, as the
                      dashboard expects; the catalogue sub-group becomes the sector)
    primary_sdg, secondary SDGs, costing_period, currency
    total / conventional / digital / AI investment
                      read from details.annual_average_costing and converted to whole
                      units of its currency using its "unit" label ("NRs billion",
                      "USD million", ...). Override a collection's unit with
                      --unit nap="NRs billion" if the source label is wrong or missing.
    portfolio sections (purpose, rationale, objectives, ... validation_notes)

Re-running the import updates portfolios with the same reference instead of duplicating
them, so it is safe to import again after the old site changes.
"""
import csv
import json
import re
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction

from core.constants import COLLECTION_KEYS
from core.management.commands.import_portfolios import Command as PortfolioImport
from core.models import User

TABLE = 'investment_portfolio_tbl'
COL_ID = 'investment_portfolio_tbl_id'
COL_CATALOGUE = 'investment_portfolio_tbl_catalogue'
COL_DETAILS = 'investment_portfolio_details'

MAGNITUDES = {
    'thousand': 1_000, 'lakh': 100_000, 'million': 1_000_000, 'crore': 10_000_000,
    'billion': 1_000_000_000, 'arba': 1_000_000_000,
}
CURRENCIES = [  # label in the unit text -> ISO code
    (r'\busd\b|us\$|\$', 'USD'),
    (r'\bnrs?\b|\bnpr\b|\brs\.?\b|rupee', 'NPR'),
    (r'\beur\b|€', 'EUR'),
]

# Portfolio sections: Django key -> where the PHP details record keeps it.
SUMMARY_SECTIONS = ['purpose', 'rationale', 'objectives', 'target_groups', 'geographic_scope']
DIRECT_SECTIONS = [
    'strategic_alignment', 'nepal_context', 'investment_opportunity', 'demand_assessment',
    'implementation', 'financing_strategy', 'stakeholder_coordination', 'performance_indicators',
    'risk_register', 'investment_readiness', 'data_sources', 'validation_notes',
]


def parse_unit(text):
    """'NRs billion' -> ('NPR', 1000000000). Returns (None, None) when it can't tell."""
    if not text:
        return None, None
    low = str(text).strip().lower()
    currency = next((code for pattern, code in CURRENCIES if re.search(pattern, low)), None)
    words = re.findall(r'[a-z]+', low)
    scale = next((MAGNITUDES[w] for w in words if w in MAGNITUDES), None)
    if scale is None and currency is not None:
        scale = 1  # e.g. "NPR" on its own: whole rupees
    return currency, scale


def decode(text):
    if isinstance(text, dict):
        return text
    text = (text or '').strip() if isinstance(text, str) else ''
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def classify(cat):
    """Same rules as classify_catalogue() in the PHP site's inc/portfolio.php."""
    if cat.get('dataset') in COLLECTION_KEYS:
        return cat['dataset']
    if cat.get('category') == 'Indicator':
        return 'sdg_indicator'
    if cat.get('layer'):
        return 'sovereign'
    if cat.get('code'):
        return 'draft'
    if not cat.get('sdg') and cat.get('investment'):
        return 'nap'
    return 'sdg_intervention'


def sdg_number(value):
    if isinstance(value, dict):
        value = value.get('sdg_number') or value.get('goal') or value.get('number')
    if isinstance(value, int):
        return value
    found = re.search(r'\d+', str(value or ''))
    return int(found.group()) if found else None


def number(value):
    if value in (None, '', '—', '-'):
        return None
    try:
        return Decimal(str(value).replace(',', ''))
    except InvalidOperation:
        return None


def read_rows(path):
    """Rows of investment_portfolio_tbl from a phpMyAdmin JSON or CSV export."""
    suffix = path.suffix.lower()
    if suffix == '.csv':
        csv.field_size_limit(sys.maxsize)
        with path.open(encoding='utf-8-sig', newline='') as handle:
            return list(csv.DictReader(handle))
    if suffix != '.json':
        raise CommandError('Use a .json or .csv export of investment_portfolio_tbl.')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as error:
        raise CommandError(f'{path.name} is not valid JSON: {error}')
    if isinstance(data, dict):
        data = [data]
    # phpMyAdmin wraps each table as {"type": "table", "name": ..., "data": [...]}.
    tables = [item for item in data if isinstance(item, dict) and item.get('type') == 'table']
    if tables:
        wanted = [t for t in tables if t.get('name') == TABLE]
        if not wanted:
            names = ', '.join(sorted(str(t.get('name')) for t in tables))
            raise CommandError(f'The export has no {TABLE} table (it has: {names}).')
        return [row for table in wanted for row in table.get('data') or []]
    return [row for row in data if isinstance(row, dict)]


def to_record(row, unit_overrides):
    """Turn one investment_portfolio_tbl row into an import_portfolios record."""
    cat = decode(row.get(COL_CATALOGUE))
    if not cat:
        raise ValueError('catalogue JSON is missing or unreadable')
    det = decode(row.get(COL_DETAILS)) or {}
    ip = det.get('investment_portfolio') if isinstance(det.get('investment_portfolio'), dict) else {}
    meta = det.get('portfolio_metadata') if isinstance(det.get('portfolio_metadata'), dict) else {}
    collection = classify(cat)

    title = str(cat.get('name') or '').strip()
    if collection == 'sdg_intervention' and title == 'ALL Interventions':
        title = f"{cat.get('sdg') or 'SDG'} — All Interventions"
    if ip.get('investment_name') and collection != 'sdg_intervention':
        title = str(ip['investment_name']).strip()
    if not title:
        title = f'Portfolio #{row.get(COL_ID)}'

    if collection == 'sovereign':
        category = cat.get('layer') or ip.get('layer') or ''
        sector = cat.get('category') or ip.get('sector') or ''
    elif collection == 'sdg_indicator':
        category = ip.get('sector') or ''  # the catalogue only says "Indicator"
        sector = ip.get('sector') or ''
    else:
        category = cat.get('category') or ip.get('sector') or ''
        sector = ip.get('sector') or ''

    alignment = ip.get('sdg_alignment') if isinstance(ip.get('sdg_alignment'), dict) else {}
    primaries = [n for n in map(sdg_number, alignment.get('primary_sdgs') or []) if n]
    if not primaries and sdg_number(cat.get('sdg')):
        primaries = [sdg_number(cat.get('sdg'))]
    secondaries = [n for n in map(sdg_number, alignment.get('secondary_sdgs') or []) if n]
    secondaries = primaries[1:] + [n for n in secondaries if n not in primaries]

    period = meta.get('investment_period') if isinstance(meta.get('investment_period'), dict) else {}
    costing = ip.get('annual_average_costing') if isinstance(ip.get('annual_average_costing'), dict) else {}
    if period.get('start_year') and period.get('end_year'):
        costing_period = f"{period['start_year']}-{period['end_year']}"
    else:
        found = re.search(r'\d{4}\s*[-–]\s*\d{4}', str(costing.get('period') or ''))
        costing_period = found.group().replace(' ', '').replace('–', '-') if found else ''

    # Money: annual_average_costing first, the catalogue's investment block as a fallback.
    inv = cat.get('investment') if isinstance(cat.get('investment'), dict) else {}
    amounts = {'total_investment': number(costing.get('total')) if costing else None}
    for part in costing.get('components') or []:
        if not isinstance(part, dict):
            continue
        label = str(part.get('component') or part.get('name') or '').lower()
        field = ('ai_investment' if 'artificial' in label or re.search(r'\bai\b', label)
                 else 'digital_investment' if 'digital' in label
                 else 'conventional_investment' if 'conventional' in label else None)
        if field:
            amounts[field] = number(part.get('amount'))
    for field, key in (('total_investment', 'total'), ('digital_investment', 'digital'), ('ai_investment', 'ai')):
        if amounts.get(field) is None:
            amounts[field] = number(inv.get(key))

    unit = unit_overrides.get(collection, costing.get('unit'))
    currency, scale = parse_unit(unit)
    has_money = any(v is not None for v in amounts.values())
    if has_money and scale is None:
        raise ValueError(f'amounts have no usable unit (got {unit!r}); pass --unit {collection}="NRs billion" or similar')
    currency = currency or costing.get('currency') or meta.get('currency') or 'NPR'
    money = {field: (str(value * scale) if value is not None else '')
             for field, value in amounts.items()}

    sections = {}
    summary = ip.get('investment_summary') if isinstance(ip.get('investment_summary'), dict) else {}
    for key in SUMMARY_SECTIONS:
        sections[key] = summary.get(key)
    for key in DIRECT_SECTIONS:
        sections[key] = ip.get(key)
    sections['monitoring_evaluation'] = ip.get('monitoring_evaluation_and_learning') or ip.get('monitoring_evaluation')

    return {
        'name': title,
        'description': ip.get('description') or cat.get('summary') or '',
        'collection': collection,
        'reference': ip.get('investment_code') or cat.get('code') or '',
        'category': str(category)[:120],
        'sector': sector,
        'primary_sdg': primaries[0] if primaries else None,
        'secondary_sdgs': secondaries,
        'costing_period': costing_period,
        'currency': currency,
        'details': {key: value for key, value in sections.items() if value not in (None, '', [], {})},
        **money,
    }


def unit_option(value):
    collection, sep, unit = value.partition('=')
    collection = collection.strip()
    if not sep or collection not in COLLECTION_KEYS or not unit.strip():
        raise ValueError
    return collection, unit.strip().strip('"\'')


class Command(BaseCommand):
    help = ('Import portfolios from a phpMyAdmin export of the old site\'s investment_portfolio_tbl '
            '(see the module docstring).')

    def add_arguments(self, parser):
        parser.add_argument('path', help='phpMyAdmin export (.json or .csv) of investment_portfolio_tbl')
        parser.add_argument('--owner', help='Email of the account that owns the imported portfolios '
                                            '(default: the first administrator).')
        parser.add_argument('--unit', action='append', default=[], metavar='COLLECTION=UNIT',
                            help='Use this unit for a collection\'s amounts instead of the one in the data, '
                                 'e.g. --unit nap="NRs billion". Repeatable.')
        parser.add_argument('--only', action='append', choices=COLLECTION_KEYS, default=[],
                            help='Import only this collection. Repeatable.')
        parser.add_argument('--dry-run', action='store_true', help='Check everything and report, but save nothing.')

    def handle(self, *args, **options):
        path = Path(options['path'])
        if not path.exists():
            raise CommandError(f'No such file: {path}')
        overrides = {}
        for value in options['unit']:
            try:
                collection, unit = unit_option(value)
            except ValueError:
                raise CommandError(f'--unit expects COLLECTION=UNIT with one of {", ".join(COLLECTION_KEYS)}; got {value!r}')
            if parse_unit(unit)[1] is None:
                raise CommandError(f'Unit not understood: {unit!r} (try e.g. "NRs billion" or "USD million").')
            overrides[collection] = unit

        if options['owner']:
            owner = User.objects.filter(email__iexact=options['owner']).first()
            if owner is None:
                raise CommandError(f'No account with email {options["owner"]}.')
        else:
            owner = User.objects.filter(role=User.Role.ADMIN).order_by('id').first()
            if owner is None:
                raise CommandError('Create an administrator first (python manage.py createsuperuser) or pass --owner.')

        rows = read_rows(path)
        if not rows:
            raise CommandError(f'No rows found in {path.name}.')

        importer = PortfolioImport()
        created, updated, skipped = Counter(), Counter(), Counter()
        problems = []
        with transaction.atomic():
            for number_, row in enumerate(rows, start=1):
                label = f'row {number_} (id {row.get(COL_ID, "?")})'
                try:
                    record = to_record(row, overrides)
                except ValueError as error:
                    problems.append(f'{label}: {error}')
                    skipped['?'] += 1
                    continue
                collection = record['collection']
                if options['only'] and collection not in options['only']:
                    continue
                try:
                    with transaction.atomic():
                        was_new = importer.save(record, owner, None, Decimal(1))
                except (ValueError, InvalidOperation, DatabaseError) as error:
                    problems.append(f'{label}: {error}')
                    skipped[collection] += 1
                    continue
                (created if was_new else updated)[collection] += 1
            if options['dry_run']:
                transaction.set_rollback(True)

        for problem in problems:
            self.stderr.write(self.style.WARNING(problem))
        verb = 'Would import' if options['dry_run'] else 'Imported'
        if skipped['?']:
            self.stdout.write(f"  {'unreadable rows':<17} {0:>4} new  {0:>4} updated  {skipped['?']:>3} skipped")
        for collection in COLLECTION_KEYS:
            if created[collection] or updated[collection] or skipped[collection]:
                self.stdout.write(f'  {collection:<17} {created[collection]:>4} new  '
                                  f'{updated[collection]:>4} updated  {skipped[collection]:>3} skipped')
        total_new, total_updated = sum(created.values()), sum(updated.values())
        self.stdout.write(self.style.SUCCESS(
            f'{verb} {total_new + total_updated} portfolios ({total_new} new, {total_updated} updated), '
            f'{sum(skipped.values())} skipped.'))
