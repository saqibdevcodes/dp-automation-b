"""Quota exports use only retained rows, with no source or archive mutation in tests."""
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
from api.odk_views import export_odk_excel, save_cleaned_export


class RowQuotaExportTests(unittest.TestCase):
    def setUp(self):
        self.original = [{'__id': str(i), 'q1': 1, 'city': 'Karachi' if i < 400 else 'Lahore'} for i in range(750)]
        self.kept = self.original[:380] + self.original[400:740]
        self.audit = {'source_count': 750, 'retained_count': 720, 'excluded_count': 30,
                      'method': 'groups', 'column': 'city',
                      'groups': [{'value': 'Karachi', 'keep': 380}, {'value': 'Lahore', 'keep': 340}]}
        self.payload = {'project_id': 99, 'form_id': 'quota-test', 'form_name': 'Quota test',
                        'selected_headers': [{'key': 'q1', 'label': 'Question'}, {'key': 'city', 'label': 'City'}],
                        'rows': self.kept, 'row_reductions': [self.audit], 'banner_cuts': ['city'],
                        'custom_codebook': {'q1': [{'code': 1, 'label': 'Yes'}]},
                        'translate_response_labels': False, 'use_survey_choices': False}

    def export(self, request, endpoint=export_odk_excel):
        with patch('api.odk_views.FORM_QUESTIONNAIRE_CACHE', {}), \
             patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views.save_form_settings'), \
             patch('api.odk_views._save_project_exported_file', return_value='quota-file') as archive, \
             contextlib.redirect_stdout(io.StringIO()):
            response = endpoint(request)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.archived = archive.call_args.kwargs['payload']
        return openpyxl.load_workbook(io.BytesIO(response.content))

    def assert_quota_workbook(self, workbook):
        self.assertEqual(workbook['Database'].max_row - 1, 720)
        rows = list(workbook['Tabulation'].values)
        question = next(index for index, row in enumerate(rows) if row[1] == 'Q1')
        self.assertEqual(rows[question + 1][3], 720)
        bases = [value for value in rows[question + 1][5:] if isinstance(value, (float, int))]
        self.assertIn(380, bases)
        self.assertIn(340, bases)
        self.assertEqual(self.archived['row_reductions'], [self.audit])
        self.assertEqual(len(self.archived['rows']), 720)

    def test_generated_workbook_both_sheets_use_retained_rows(self):
        before = copy.deepcopy(self.original)
        request = APIRequestFactory().post('/api/odk/export-excel/', self.payload, format='json')
        self.assert_quota_workbook(self.export(request))
        self.assertEqual(self.original, before)

    def test_save_cleaned_copy_preserves_original_snapshot_and_reduction_record(self):
        snapshot = {**self.payload, 'rows': self.original, 'row_reductions': []}
        before = copy.deepcopy(snapshot)
        request = APIRequestFactory().post('/api/odk/exported-files/original/save-cleaned/', {
            'project_id': 99, 'rows': self.kept, 'row_reductions': [self.audit]}, format='json')
        with patch('api.odk_views._archive_query') as query:
            query.return_value.values_list.return_value.first.return_value = snapshot
            workbook = self.export(request, lambda req: save_cleaned_export(req, 'original'))
        self.assert_quota_workbook(workbook)
        self.assertEqual(snapshot, before)


if __name__ == '__main__':
    unittest.main()
