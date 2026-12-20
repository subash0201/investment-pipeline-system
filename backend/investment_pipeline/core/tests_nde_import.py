"""Tests for import_nde_export: rows shaped like the old site's investment_portfolio_tbl."""
import csv
import io
import json
import tempfile
from decimal import Decimal
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from .management.commands.import_nde_export import parse_unit
from .models import Project, Stage, User


def costing(unit, total, conventional, digital, ai, period='2026-2030 (annual average)'):
    return {
        'period': period, 'unit': unit, 'total': total,
        'components': [
            {'component': 'Conventional Investment', 'amount': conventional},
            {'component': 'Digital Investment', 'amount': digital},
            {'component': 'Artificial Intelligence (AI) Investment', 'amount': ai},
        ],
    }


def details(code, name, primary, secondary=(), cost=None, start=2026, end=2030, **extra):
    return {
        'schema_version': '2.0.0',
        'portfolio_metadata': {'currency': 'NPR', 'investment_period': {'start_year': start, 'end_year': end}},
        'investment_portfolio': {
            'investment_code': code, 'investment_name': name,
            'sector': extra.pop('sector', 'Poverty Reduction and Social Protection'),
            'description': extra.pop('description', f'{name} in Nepal.'),
            'sdg_alignment': {
                'primary_sdgs': [{'sdg_number': primary}],
                'secondary_sdgs': [{'sdg_number': n} for n in secondary],
            },
            'annual_average_costing': cost or costing(None, None, None, None, None, period='2026-2030'),
            'investment_summary': {
                'purpose': f'Finance {name}.',
                'objectives': ['Expand coverage', 'Improve targeting'],
                'geographic_scope': {'countrywide': True, 'provinces': 7},
            },
            'risk_register': [{'risk': 'Delayed financing', 'likelihood': 'Medium'}],
            'monitoring_evaluation_and_learning': {'reporting_frequency': 'Quarterly'},
            **extra,
        },
    }


def row(id_, catalogue, detail):
    return {
        'investment_portfolio_tbl_id': str(id_),
        'investment_portfolio_tbl_catalogue': json.dumps(catalogue),
        'investment_portfolio_details': json.dumps(detail),
        'investment_portfolio_img': '',
        'timestamp': '2026-08-04 18:36:52',
    }


ROWS = [
    row(1, {'id': '1', 'code': None, 'sdg': 'SDG 1', 'category': None, 'name': 'ALL Interventions',
            'investment': {'total': 344.99, 'digital': 68.998, 'ai': 55.1984}},
        details('1_SDG1_INV_001', 'ALL Interventions', 1, (2, 5),
                costing('NRs billion', 344.99, 220.7936, 68.998, 55.1984))),
    row(126, {'id': '1', 'code': None, 'sdg': 'SDG 1', 'category': 'Indicator',
              'name': 'Poverty $1.9 per day (PPP value)', 'investment': {'total': 17.2495}},
        details('1_SDG1_IND_001', 'Poverty $1.9 per day (PPP value)', 1, (2,),
                costing('NRs billion', 17.2495, 11.03968, 3.4499, 2.75992))),
    row(392, {'id': '1', 'code': None, 'sdg': None, 'category': 'Agriculture and Food Security (AFS)',
              'name': '1: National Capacity Building', 'investment': {'total': 500, 'digital': 125, 'ai': 80}},
        details('NAP_AFS_01', '1: National Capacity Building', 2, (13,), start=2021, end=2050,
                cost=costing('USD million', 500, 295, 125, 80, period='2021-2050 (NAP programme horizon)'))),
    row(456, {'id': '1', 'code': 'L1-01', 'sdg': None, 'layer': 'Layer I — Physical sovereign infrastructure',
              'category': 'National energy-for-compute infrastructure', 'name': 'Renewable electricity',
              'investment': None},
        details('L1-01', 'Renewable electricity', 9, (7, 16))),
    row(816, {'id': '1', 'code': '8_SDG8_INT_001', 'sdg': 'SDG 8',
              'category': 'Jobs, Skills and Labor Migration portfolios',
              'name': 'Digital Job Matching & Vacancy Board', 'investment': None},
        details('8_SDG8_INT_001', 'Digital Job Matching & Vacancy Board', 8, (1, 4))),
]


def phpmyadmin_export(rows):
    """The shape phpMyAdmin's JSON export plugin writes."""
    return [
        {'type': 'header', 'version': '5.2.3', 'comment': 'Export to JSON plugin for PHPMyAdmin'},
        {'type': 'database', 'name': 'jtechcom_investm_886_portf_db'},
        {'type': 'table', 'name': 'nde_users', 'database': 'jtechcom_investm_886_portf_db', 'data': []},
        {'type': 'table', 'name': 'investment_portfolio_tbl', 'database': 'jtechcom_investm_886_portf_db',
         'data': rows},
    ]


class NdeImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser('admin@example.com', 'pw')

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_import(self, data, *args, name='export.json'):
        path = self.folder / name
        if name.endswith('.json'):
            path.write_text(json.dumps(data), encoding='utf-8')
        else:
            path.write_text(data, encoding='utf-8')
        out, err = io.StringIO(), io.StringIO()
        call_command('import_nde_export', str(path), *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_imports_every_collection_from_a_phpmyadmin_export(self):
        out, err = self.run_import(phpmyadmin_export(ROWS))
        self.assertEqual(err, '')
        self.assertIn('Imported 5 portfolios (5 new, 0 updated), 0 skipped.', out)
        by_ref = {p.reference: p for p in Project.objects.all()}
        self.assertEqual({p.collection for p in by_ref.values()},
                         {'sdg_intervention', 'sdg_indicator', 'nap', 'sovereign', 'draft'})

        sdg = by_ref['1_SDG1_INV_001']
        self.assertEqual(sdg.name, 'SDG 1 — All Interventions')
        self.assertEqual(sdg.stage, Stage.REGISTERED)
        self.assertEqual(sdg.owner, self.admin)
        self.assertEqual(sdg.currency, 'NPR')
        self.assertEqual(sdg.costing_period, '2026-2030')
        self.assertEqual(sdg.total_investment, Decimal('344990000000.00'))
        self.assertEqual(sdg.conventional_investment, Decimal('220793600000.00'))
        self.assertEqual(sdg.digital_investment, Decimal('68998000000.00'))
        self.assertEqual(sdg.ai_investment, Decimal('55198400000.00'))
        self.assertEqual(sdg.primary_sdg, 1)
        self.assertEqual(sorted(sdg.sdgs.values_list('goal', flat=True)), [1, 2, 5])
        self.assertEqual(sdg.details['purpose'], 'Finance ALL Interventions.')
        self.assertEqual(sdg.details['objectives'], '• Expand coverage\n• Improve targeting')
        self.assertEqual(sdg.details['monitoring_evaluation'], 'Reporting frequency: Quarterly')
        self.assertIn('Delayed financing', sdg.details['risk_register'])

        indicator = by_ref['1_SDG1_IND_001']
        self.assertEqual(indicator.category, 'Poverty Reduction and Social Protection')

        nap = by_ref['NAP_AFS_01']
        self.assertEqual(nap.currency, 'USD')
        self.assertEqual(nap.total_investment, Decimal('500000000.00'))
        self.assertEqual(nap.costing_period, '2021-2050')
        self.assertEqual(nap.category, 'Agriculture and Food Security (AFS)')

        sovereign = by_ref['L1-01']
        self.assertEqual(sovereign.category, 'Layer I — Physical sovereign infrastructure')
        self.assertEqual(sovereign.sector, 'National energy-for-compute infrastructure')
        self.assertIsNone(sovereign.total_investment)
        self.assertEqual(sorted(sovereign.sdgs.values_list('goal', flat=True)), [7, 9, 16])

        draft = by_ref['8_SDG8_INT_001']
        self.assertEqual(draft.name, 'Digital Job Matching & Vacancy Board')
        self.assertEqual(draft.category, 'Jobs, Skills and Labor Migration portfolios')

    def test_reimport_updates_instead_of_duplicating(self):
        self.run_import(phpmyadmin_export(ROWS))
        changed = [dict(r) for r in ROWS]
        detail = json.loads(changed[2]['investment_portfolio_details'])
        detail['investment_portfolio']['investment_name'] = 'Capacity Building (revised)'
        changed[2]['investment_portfolio_details'] = json.dumps(detail)
        out, _ = self.run_import(phpmyadmin_export(changed))
        self.assertIn('(0 new, 5 updated)', out)
        self.assertEqual(Project.objects.count(), 5)
        self.assertEqual(Project.objects.get(reference='NAP_AFS_01').name, 'Capacity Building (revised)')

    def test_dry_run_saves_nothing(self):
        out, _ = self.run_import(phpmyadmin_export(ROWS), '--dry-run')
        self.assertIn('Would import 5 portfolios', out)
        self.assertFalse(Project.objects.exists())

    def test_unit_override_and_only(self):
        self.run_import(phpmyadmin_export(ROWS), '--only', 'nap', '--unit', 'nap=NRs billion')
        nap = Project.objects.get()
        self.assertEqual(nap.collection, 'nap')
        self.assertEqual(nap.currency, 'NPR')
        self.assertEqual(nap.total_investment, Decimal('500000000000.00'))

    def test_row_without_a_usable_unit_is_skipped_not_guessed(self):
        bad = dict(ROWS[0])
        detail = json.loads(bad['investment_portfolio_details'])
        detail['investment_portfolio']['annual_average_costing']['unit'] = None
        bad['investment_portfolio_details'] = json.dumps(detail)
        out, err = self.run_import([bad, ROWS[3], {'investment_portfolio_tbl_id': '9'}])
        self.assertIn('no usable unit', err)
        self.assertIn('catalogue JSON is missing', err)
        self.assertIn('Imported 1 portfolios (1 new, 0 updated), 2 skipped.', out)
        self.assertEqual(list(Project.objects.values_list('reference', flat=True)), ['L1-01'])

    def test_csv_export(self):
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(ROWS[0]))
        writer.writeheader()
        writer.writerows(ROWS)
        out, _ = self.run_import(buffer.getvalue(), name='export.csv')
        self.assertIn('Imported 5 portfolios', out)

    def test_export_without_the_table(self):
        with self.assertRaisesMessage(CommandError, 'has no investment_portfolio_tbl table'):
            self.run_import(phpmyadmin_export(ROWS)[:3])

    def test_bad_unit_option(self):
        with self.assertRaisesMessage(CommandError, '--unit expects'):
            self.run_import(phpmyadmin_export(ROWS), '--unit', 'nowhere=NRs billion')

    def test_parse_unit(self):
        self.assertEqual(parse_unit('NRs billion'), ('NPR', 1_000_000_000))
        self.assertEqual(parse_unit('USD million'), ('USD', 1_000_000))
        self.assertEqual(parse_unit('Rs. crore'), ('NPR', 10_000_000))
        self.assertEqual(parse_unit('NPR'), ('NPR', 1))
        self.assertEqual(parse_unit(None), (None, None))
        self.assertEqual(parse_unit('units'), (None, None))
