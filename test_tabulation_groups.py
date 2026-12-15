import contextlib
import copy
import io
import os
import unittest
from unittest.mock import patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()

import openpyxl
from rest_framework.test import APIRequestFactory
from api.odk_views import export_odk_excel


class VerticalGroupExportTests(unittest.TestCase):
    def setUp(self):
        self.keys = ['sec_a1', 'sec_a2', 'sec_b', 'sec_c', 'sec_d', 'sec_e1']
        self.group = {
            'heading': 'SEC', 'label': 'Socioeconomic class',
            'members': [{'key': key, 'label': key[4:].upper(), 'code': idx + 1, 'value': 1}
                        for idx, key in enumerate(self.keys)],
        }
        self.payload = {
            'form_id': 'vertical_group_regression',
            'selected_headers': [{'key': 'city', 'label': 'City'}] +
                                [{'key': key, 'label': 'SEC'} for key in self.keys],
            'banner_cuts': ['city'] + self.keys,
            'rows': [
                {'city': 'Karachi', 'sec_a1': 1, 'sec_a2': 1},
                {'city': 'Karachi', 'sec_b': '1.0'},
                {'city': 'Lahore', 'sec_d': 1},
                {'city': 'Lahore', 'sec_a1': 0},
                {'city': 'Empty'},
            ],
            'tabulation_groups': [self.group],
        }

    def export(self, payload=None):
        request = APIRequestFactory().post('/api/odk/export-excel/', payload or self.payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views.save_form_settings') as save, \
             patch('api.odk_views._save_project_exported_file'), \
             contextlib.redirect_stdout(io.StringIO()):
            response = export_odk_excel(request)
        self.saved = save
        return response

    def test_sec_group_layout_counts_bases_and_original_columns(self):
        response = self.export()
        self.assertEqual(response.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        ws = wb['Tabulation']
        text_row = next(r for r in range(1, ws.max_row + 1) if ws.cell(r, 2).value == self.group['label'])
        self.assertEqual(ws.cell(text_row - 2, 2).value, 'SEC')
        self.assertEqual(ws.cell(text_row - 1, 2).value, 'Base')
        self.assertEqual(ws.cell(text_row - 1, 4).value, 4)  # Once per respondent, including an answered zero.
        for idx, expected_count in enumerate([1, 1, 1, 0, 1, 0]):
            r = text_row + 1 + idx
            self.assertEqual(ws.cell(r, 2).value, self.group['members'][idx]['label'])
            self.assertEqual(ws.cell(r, 3).value, idx + 1)
            self.assertEqual(ws.cell(r, 5).value, expected_count)
            self.assertEqual(ws.cell(r, 4).value, expected_count / 4)
        # Banner categories sort alphabetically: Empty, Karachi, Lahore.
        self.assertEqual(ws.cell(text_row - 1, 6).value, 0)
        self.assertEqual(ws.cell(text_row - 1, 8).value, 2)
        self.assertEqual(ws.cell(text_row + 1, 9).value, 1)
        self.assertEqual(ws.cell(text_row + 1, 8).value, 0.5)
        self.assertFalse(any(str(c.value).startswith('SEC_') for c in ws['B']))
        self.assertEqual([c.value for c in wb['Database'][1]][1:], ['City', 'SEC'])
        self.assertEqual([wb['Database'].cell(r, 3).value for r in range(2, 7)], ['1; 2', 3, 5, None, None])
        self.assertEqual(self.saved.call_args.args[2]['tabulation_groups'], [self.group])

    def test_custom_order_codes_selected_value_and_no_scale_summaries(self):
        group = self.payload['tabulation_groups'][0]
        group['members'] = list(reversed(group['members'][:5]))
        group['members'][0].update(code='Custom', value='yes', label='Custom D')
        self.payload['rows'][0]['sec_d'] = 'yes'
        response = self.export()
        self.assertEqual(response.status_code, 200)
        ws = openpyxl.load_workbook(io.BytesIO(response.content))['Tabulation']
        row = next(c.row for c in ws['B'] if c.value == 'Custom D')
        self.assertEqual(ws.cell(row, 3).value, 'Custom')
        self.assertEqual(ws.cell(row, 5).value, 1)
        self.assertNotIn('Mean', [c.value for c in ws['B']])

    def test_invalid_or_stale_groups_return_actionable_errors(self):
        invalid_groups = []
        stale = copy.deepcopy(self.group)
        stale['members'][0]['key'] = 'old_variable'
        invalid_groups.append(stale)
        duplicate = copy.deepcopy(self.group)
        duplicate['members'][1]['code'] = '1.0'
        invalid_groups.append(duplicate)
        single = copy.deepcopy(self.group)
        single['members'] = single['members'][:1]
        invalid_groups.append(single)
        for group in invalid_groups:
            with self.subTest(group=group):
                payload = {**self.payload, 'tabulation_groups': [group]}
                response = self.export(payload)
                self.assertEqual(response.status_code, 400)
                self.assertIn('error', response.data)
        response = self.export({**self.payload, 'tabulation_groups': [self.group, self.group]})
        self.assertEqual(response.status_code, 400)

    def test_all_missing_group_has_zero_base_and_keeps_options(self):
        self.payload['rows'] = [{'city': 'Karachi'}]
        ws = openpyxl.load_workbook(io.BytesIO(self.export().content))['Tabulation']
        row = next(c.row for c in ws['B'] if c.value == self.group['label'])
        self.assertEqual(ws.cell(row - 1, 4).value, 0)
        self.assertEqual(ws.cell(row + 1, 4).value, 0)
        self.assertEqual(ws.cell(row + 6, 2).value, 'E1')


if __name__ == '__main__':
    unittest.main()
