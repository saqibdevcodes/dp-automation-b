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
from api.external_screener import merge_screener, screener_key
from api.odk_views import export_odk_excel, get_py_cell_value, get_external_screener


class ExternalScreenerTests(unittest.TestCase):
    def setUp(self):
        self.data = {'headers': [{'key': 'respondent', 'label': 'Respondent ID'},
                                {'key': 'city', 'label': 'Screener city'},
                                {'key': 's1', 'label': 'Gender'},
                                {'key': '__id', 'label': 'Submission ID', 'is_metadata': True}],
                     'rows': [{'respondent': 'A', 'city': 1, 's1': 2}, {'respondent': 'B', 'city': 2, 's1': 1}],
                     'choices': {'city': [{'code': 1, 'label': 'Karachi'}, {'code': 2, 'label': 'Lahore'}],
                                 's1': [{'code': 1, 'label': 'Male'}, {'code': 2, 'label': 'Female'}]},
                     'question_types': {'city': 'select_one city'}}
        self.config = {'enabled': True, 'form_id': 'screening', 'screener_key': 'respondent', 'main_key': 'link'}
        self.payload = {'project_id': 99, 'form_id': 'main', 'external_screener': self.config,
                        'selected_headers': [{'key': 'city', 'label': 'Main city'}, {'key': 'q', 'label': 'Rating'}],
                        'rows': [{'link': ' a ', 'city': 'Main A', 'q': 5},
                                 {'link': 'B', 'city': 'Main B', 'q': 2}, {'link': 'unknown', 'city': 'Main C', 'q': 3}],
                        'banner_cuts': [screener_key('city')]}

    def export(self, payload=None, data=None):
        request = APIRequestFactory().post('/api/odk/export-excel/', payload or self.payload, format='json')
        with patch('api.odk_views.load_external_screener', return_value=data or self.data) as load, \
             patch('api.odk_views.FORM_QUESTIONNAIRE_CACHE', {}), \
             patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views.save_form_settings') as save, \
             patch('api.odk_views._save_project_exported_file') as archive, \
             contextlib.redirect_stdout(io.StringIO()):
            response = export_odk_excel(request)
        self.load, self.save, self.archive = load, save, archive
        return response

    def test_matching_prepends_namespaced_questions_preserves_main_rows_and_codes(self):
        before = copy.deepcopy(self.payload)
        response = self.export()
        self.assertEqual(response.status_code, 200)
        self.load.assert_called_once_with(99, 'screening')
        workbook = openpyxl.load_workbook(io.BytesIO(response.content))
        self.assertEqual(list(workbook['Database'].values), [
            ('SR#', 'Respondent ID', 'Screener city', 'Gender', 'Main city', 'Rating'),
            (1, 'A', 1, 2, 'Main A', 5), (2, 'B', 2, 1, 'Main B', 2), (3, None, None, None, 'Main C', 3)])
        sheet = workbook['Tabulation']
        row = next(cell.row for cell in sheet['B'] if cell.value == 'Rating')
        self.assertEqual([sheet.cell(row - 1, col).value for col in (4, 6, 8)], [3, 1, 1])
        self.assertIn('Karachi', [cell.value for cell in sheet['B']])
        self.assertIn('Female', [cell.value for cell in sheet['B']])
        self.assertEqual(self.save.call_args.args[2]['external_screener'], self.config)
        self.assertEqual(self.archive.call_args.kwargs['payload']['screener_match_summary'], {'matched': 2, 'unmatched': 1})
        self.assertEqual(self.payload, before)

    def test_screener_remains_before_common_headers_and_samples_in_rotated_export(self):
        payload = copy.deepcopy(self.payload)
        payload['selected_headers'] = [{'key': key, 'label': key} for key in ('city', 'samp1', 'Q1_r1', 'samp2', 'Q1_r2')]
        payload['rows'] = [{'link': 'A', 'city': 'Main', 'samp1': 'QT1', 'Q1_r1': 2, 'samp2': 'BT2', 'Q1_r2': 5}]
        payload['header_rotations'] = {'common_headers': ['city'], 'rotations': [
            {'id': 1, 'sample_header': 'samp1', 'headers': ['samp1', 'Q1_r1']},
            {'id': 2, 'sample_header': 'samp2', 'headers': ['samp2', 'Q1_r2']}]}
        response = self.export(payload)
        self.assertEqual(response.status_code, 200)
        workbook = openpyxl.load_workbook(io.BytesIO(response.content))
        self.assertEqual(list(workbook['Database'].values)[1], (1, 'A', 1, 2, 'Main', 'BT2', 5, 'QT1', 2))
        self.assertEqual(workbook['Tabulation'].cell(2, 8).value, 'BT2')

    def test_ambiguous_and_missing_matches_do_not_save_an_export(self):
        duplicate = {**self.data, 'rows': self.data['rows'] + [{'respondent': 'a', 'city': 2}]}
        for payload, data, message in [
            (self.payload, duplicate, 'duplicate'),
            ({**self.payload, 'rows': [{'link': 'missing', 'q': 1}]}, self.data, 'No current form responses'),
            ({**self.payload, 'external_screener': {**self.config, 'main_key': ''}}, self.data, 'matching header'),
            ({**self.payload, 'external_screener': {**self.config, 'form_id': 'main'}}, self.data, 'different form'),
        ]:
            with self.subTest(message=message):
                response = self.export(payload, data)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.data['error'])
                self.save.assert_not_called()
                self.archive.assert_not_called()

    def test_blank_ids_never_match_and_leading_zero_ids_remain_distinct(self):
        data = {**self.data, 'rows': [{'respondent': '', 'city': 'Never'},
                                    {'respondent': '001', 'city': 'Zero'}, {'respondent': '1.0', 'city': 'One'}]}
        rows = [{'link': ''}, {'link': '001'}, {'link': 1}]
        joined, _, summary = merge_screener(rows, [], data, self.config, get_py_cell_value)
        self.assertEqual([row[screener_key('city')] for row in joined], ['', 'Zero', 'One'])
        self.assertEqual(summary, {'matched': 2, 'unmatched': 1})

    def test_loading_uses_the_selected_project_and_fetches_all_screener_rows(self):
        request = APIRequestFactory().get('/unused/')
        with patch('api.odk_views.get_odk_session', return_value=('token', None)), \
             patch('api.odk_views.get_form_questionnaire_labels', return_value={'s1': 'Gender'}), \
             patch('api.odk_views.fetch_odata_collection_chunked', return_value=[{'s1': 1}, {'s1': 2}]) as fetch:
            response = get_external_screener(request, 21, 'Screen form')
        self.assertEqual(response.status_code, 200)
        self.assertIn('/projects/21/forms/Screen%20form.svc/Submissions', fetch.call_args.args[0])
        self.assertEqual(len(response.data['rows']), 2)
        self.assertEqual(response.data['headers'][0]['label'], 'Gender')
