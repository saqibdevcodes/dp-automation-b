import contextlib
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


class OutsourceExportCodeTests(unittest.TestCase):
    def export(self, payload):
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views.save_form_settings') as save, \
             patch('api.odk_views._save_project_exported_file'), \
             contextlib.redirect_stdout(io.StringIO()):
            response = export_odk_excel(request)
        self.assertEqual(response.status_code, 200)
        self.saved_settings = save.call_args.args[2]
        return openpyxl.load_workbook(io.BytesIO(response.content))

    def test_database_maps_every_external_value_and_preserves_assigned_codes(self):
        for survey_mode in (True, False):
            codes = [{'code': str(200 + i), 'raw_value': f'Department {i}', 'label': f'Department label {i}'} for i in range(65)]
            payload = {
                'form_id': 'external_codes_test', 'use_survey_choices': survey_mode,
                'selected_headers': [{'key': 'q1', 'label': 'Question'}],
                'rows': [{'Id': i + 1, 'q1': 1} for i in range(65)],
                'custom_codebook': {'Department': codes},
                'outsource_data': {
                    'match_key_a': 'Id', 'match_key_b': 'Id',
                    'rows': [{'Id': i + 1, 'Department': f'Department {i}'} for i in range(65)],
                    'selected_cuts': [{'key': 'Department', 'label': 'Department'}]
                }
            }
            wb = self.export(payload)
            self.assertEqual([wb['Database'].cell(i + 2, 3).value for i in range(65)], list(range(200, 265)))
            self.assertEqual(self.saved_settings['custom_codebook']['Department'], codes)

    def test_database_and_tabulation_use_same_codes_including_zero_and_aliases(self):
        payload = {
            'form_id': 'external_alias_codes_test',
            'selected_headers': [{'key': 'group/Region', 'label': 'Region', 'isOutsource': True}],
            'rows': [{'Region': 'North'}, {'Region': 'North'}, {'Region': 'South'}, {}],
            'banner_cuts': ['group/Region'],
            'custom_codebook': {'region': [
                {'raw_value': 'North', 'code': '0', 'label': 'Northern'},
                {'raw_value': 'South', 'code': '9', 'label': 'Southern'}
            ]}
        }
        wb = self.export(payload)
        self.assertEqual([wb['Database'].cell(i, 2).value for i in range(2, 6)], [0, 0, 9, None])
        tab = wb['Tabulation']
        self.assertEqual(tab['F2'].value, 'Northern')
        self.assertEqual(tab['H2'].value, 'Southern')
        north = next(cell.row for cell in tab['B'] if cell.value == 'Northern')
        south = next(cell.row for cell in tab['B'] if cell.value == 'Southern')
        self.assertEqual(tab.cell(north, 5).value, 2)
        self.assertEqual(tab.cell(south, 5).value, 1)

    def test_range_codes_are_not_recoded_as_original_numeric_file_values(self):
        payload = {
            'form_id': 'external_range_codes_test',
            'selected_headers': [{'key': 'Age', 'label': 'Age', 'isOutsource': True}],
            'rows': [{'Age': 1}, {'Age': 25}], 'banner_cuts': ['Age'],
            'custom_codebook': {'Age': [
                {'raw_value': '1', 'code': '90', 'label': 'Original one'},
                {'raw_value': '25', 'code': '91', 'label': 'Original twenty-five'}
            ]},
            'cut_ranges': {'Age': [
                {'operator': 'less_than', 'max': 18, 'code': '1', 'label': 'Under 18'},
                {'operator': 'greater_than_equal', 'min': 18, 'code': '2', 'label': '18 and above'}
            ]}
        }
        wb = self.export(payload)
        self.assertEqual([wb['Database'].cell(i, 2).value for i in (2, 3)], [1, 2])
        tab = wb['Tabulation']
        under = next(cell.row for cell in tab['B'] if cell.value == 'Under 18')
        self.assertEqual(tab.cell(under, 5).value, 1)
        self.assertEqual(tab.cell(under, 7).value, 1)


if __name__ == '__main__':
    unittest.main()
