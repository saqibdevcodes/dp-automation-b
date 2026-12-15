import contextlib
import copy
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()

import openpyxl
from rest_framework.test import APIRequestFactory
from api.odk_views import export_odk_excel
from api.database_column_order import apply_database_column_order
from api.database_groups import prepare_database_groups


class DatabaseGroupExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads((Path(__file__).parent / 'test_fixtures/database_groups.json').read_text(encoding='utf-8'))
        self.payload = {'form_id': 'database_groups_test', 'selected_headers': self.fixture['headers'],
                        'rows': self.fixture['rows'], 'database_groups': self.fixture['groups'], 'banner_cuts': []}

    def export(self, payload=None, ok=True):
        request = APIRequestFactory().post('/api/odk/export-excel/', payload or self.payload, format='json')
        with patch('api.odk_views.FORM_QUESTIONNAIRE_CACHE', {}), \
             patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views.save_form_settings') as save, \
             patch('api.odk_views._save_project_exported_file') as archive, \
             contextlib.redirect_stdout(io.StringIO()):
            response = export_odk_excel(request)
        self.saved = save
        self.archived = archive
        if not ok:
            self.assertEqual(response.status_code, 400)
            self.saved.assert_not_called()
            self.archived.assert_not_called()
            return response
        self.assertEqual(response.status_code, 200)
        return openpyxl.load_workbook(io.BytesIO(response.content))

    def test_nested_groups_codes_labels_copies_and_multi_selections(self):
        before = copy.deepcopy(self.payload)
        for direction in ('column_wise', 'row_wise', 'header_only'):
            with self.subTest(direction=direction):
                wb = self.export({**self.payload, 'excel_styling': {'coloringDirection': direction}})
                sheet = wb['Database']
                self.assertEqual([cell.value for cell in sheet[1]], ['SR#'] + self.fixture['expected_headers'])
                self.assertEqual([[cell.value for cell in row][1:] for row in list(sheet.rows)[1:]], self.fixture['expected_rows'])
                self.assertEqual(self.saved.call_args.args[2]['database_groups'], self.fixture['groups'])
                self.assertEqual(self.archived.call_args.kwargs['payload']['database_groups'], self.fixture['groups'])
        self.assertEqual(self.payload, before)

    def test_keep_sources_and_repeated_output_copies_do_not_change_tabulation(self):
        baseline = self.export({**self.payload, 'database_groups': []})
        group = self.payload['database_groups'][0]
        group['keep_sources'] = True
        group['outputs'].append({'name': 'SEC again', 'format': 'codes'})
        wb = self.export()
        headers = [cell.value for cell in wb['Database'][1]]
        self.assertEqual(headers, ['SR#', 'City', 'SEC', 'SEC words', 'SEC combined', 'SEC again', 'SEC detail'] + ['SEC'] * 4)
        self.assertEqual(wb['Database'].cell(4, 6).value, '1; 2')
        self.assertEqual(wb['Database'].cell(2, 8).value, 1)
        self.assertEqual(list(wb['Tabulation'].values), list(baseline['Tabulation'].values))

    def test_explicit_empty_groups_retains_original_columns(self):
        wb = self.export({**self.payload, 'database_groups': []})
        self.assertEqual([cell.value for cell in wb['Database'][1]], ['SR#'] + [h['label'] for h in self.fixture['headers']])
        self.assertEqual(wb['Database'].cell(2, 3).value, 1)

    def test_selected_zero_text_codes_raw_matching_and_shared_sources(self):
        payload = {'form_id': 'database_groups_test', 'selected_headers': [{'key': 'flag', 'label': 'Flag'}],
                   'rows': [{'flag': 0}, {'flag': 1}],
                   'custom_codebook': {'flag': [{'raw_value': '0', 'code': 99, 'label': 'Recoded zero'}]},
                   'database_groups': [
                       {'label': 'Zero group', 'members': [{'key': 'flag', 'value': '0.0', 'code': 0, 'label': 'Zero'}],
                        'outputs': [{'name': 'Zero', 'format': 'codes'}], 'keep_sources': True},
                       {'label': 'Words', 'members': [{'key': 'flag', 'value': 1, 'code': 'Yes', 'label': 'Selected'}],
                        'outputs': [{'name': 'Words', 'format': 'codes'}]},
                   ]}
        wb = self.export(payload)
        self.assertEqual(list(wb['Database'].values), [('SR#', 'Zero', 'Words', 'Flag'), (1, 0, None, 99), (2, None, 'Yes', 1)])

    def test_first_match_and_explicit_conflict_error(self):
        group = self.payload['database_groups'][0]
        group['multiple'] = 'first'
        wb = self.export()
        self.assertEqual(wb['Database']['C4'].value, 1)
        self.assertEqual(wb['Database']['F4'].value, 10)
        group['multiple'] = 'error'
        response = self.export(ok=False)
        self.assertIn('multiple options matched', response.data['error'])
        self.assertIn('row 4', response.data['error'])

    def test_invalid_or_stale_layouts_fail_before_saving(self):
        for patch_group in (
            {'members': []}, {'outputs': []}, {'outputs': [{'name': 'SEC', 'format': 'invalid'}]},
            {'separator': ''}, {'multiple': 'unknown'},
            {'members': [{'key': 'removed', 'code': 1, 'value': 1, 'label': 'Old variable'}]},
        ):
            with self.subTest(patch_group=patch_group):
                group = copy.deepcopy(self.fixture['groups'][0])
                group.update(patch_group)
                if patch_group == {'outputs': []}:
                    group['members'][0]['outputs'] = []
                self.export({**self.payload, 'database_groups': [group]}, ok=False)

    def test_empty_dataset_keeps_configured_columns(self):
        wb = self.export({**self.payload, 'rows': []})
        self.assertEqual(wb['Database'].max_row, 1)
        self.assertEqual([cell.value for cell in wb['Database'][1]][1:], self.fixture['expected_headers'])

    def option_payload(self):
        fixture = json.loads((Path(__file__).parent / 'test_fixtures/database_question_options.json').read_text(encoding='utf-8'))
        return fixture, {**self.payload, 'selected_headers': fixture['headers'], 'rows': fixture['rows'], 'database_groups': fixture['groups']}

    def test_question_options_fixed_columns_question_heading_and_styles(self):
        fixture, payload = self.option_payload()
        before = copy.deepcopy(payload)
        for direction in ('column_wise', 'row_wise', 'header_only'):
            with self.subTest(direction=direction):
                wb = self.export({**payload, 'excel_styling': {'coloringDirection': direction}})
                sheet = wb['Database']
                self.assertEqual([cell.value for cell in sheet[2]][2:], fixture['expected_headers'][1:])
                self.assertEqual(sheet['B1'].value, 'City')
                self.assertEqual(sheet['C1'].value, fixture['groups'][0]['label'])
                self.assertEqual([[cell.value for cell in row][1:] for row in list(sheet.rows)[2:]], fixture['expected_rows'])
                self.assertEqual({str(merged) for merged in sheet.merged_cells.ranges}, {'A1:A2', 'B1:B2', 'C1:I1'})
                self.assertEqual(sheet.freeze_panes, 'B3')
                self.assertEqual(self.saved.call_args.args[2]['database_groups'], fixture['groups'])
                self.assertEqual(self.archived.call_args.kwargs['payload']['database_groups'], fixture['groups'])
        self.assertEqual(payload, before)
        baseline = self.export({**payload, 'database_groups': []})
        self.assertEqual(list(wb['Tabulation'].values), list(baseline['Tabulation'].values))

    def test_question_options_with_repeated_rotation_blocks_and_custom_codes(self):
        fixture, payload = self.option_payload()
        payload['rows'] = [fixture['rows'][0]]
        payload['database_groups'][0]['format'] = 'both'
        payload['database_groups'][0]['options'][0]['code'] = 10
        payload['header_rotations'] = {'common_headers': ['city'], 'rotations': [
            {'id': 1, 'headers': ['s14']}, {'id': 2, 'headers': ['s14']}]}
        sheet = self.export(payload)['Database']
        self.assertEqual(sheet['C1'].value, fixture['groups'][0]['label'])
        self.assertEqual(sheet['J1'].value, fixture['groups'][0]['label'])
        self.assertEqual(sheet['C3'].value, '10 (Quorma)')
        self.assertEqual(sheet['J3'].value, '10 (Quorma)')
        self.assertEqual(sheet['H3'].value, '6 (Haleem)')
        self.assertIsNone(sheet['D3'].value)
        self.assertEqual({str(merged) for merged in sheet.merged_cells.ranges}, {
            'A1:A2', 'B1:B2', 'C1:I1', 'J1:P1'})
        self.assertEqual(sheet.freeze_panes, 'B3')

    def test_question_options_reordering_labels_sources_and_empty_data(self):
        fixture, payload = self.option_payload()
        group = payload['database_groups'][0]
        group['options'].reverse()
        group['format'] = 'labels'
        group['keep_sources'] = True
        payload['rows'] = [fixture['rows'][0]]
        sheet = self.export(payload)['Database']
        self.assertEqual(sheet['D3'].value, 'Haleem')
        self.assertEqual(sheet['I3'].value, 'Quorma')
        self.assertEqual(sheet['J3'].value, '6 1 3')
        self.assertEqual(sheet['J1'].value, fixture['headers'][1]['label'])
        empty = self.export({**payload, 'rows': []})['Database']
        self.assertEqual(empty.max_row, 2)
        self.assertEqual(empty['C2'].value, 'None of these')

    def test_question_options_unknown_codes_and_invalid_definitions_rejected(self):
        fixture, payload = self.option_payload()
        for patch_group in (
            {'key': 'removed'}, {'options': []}, {'format': 'unknown'},
            {'options': [{'value': 1, 'code': 1, 'label': 'A'}, {'value': '1.0', 'code': 2, 'label': 'B'}]},
            {'options': [{'value': '1 2', 'code': 1, 'label': 'A'}]},
            {'options': [{'value': 1, 'code': '', 'label': 'A'}]},
        ):
            with self.subTest(patch_group=patch_group):
                self.export({**payload, 'database_groups': [{**fixture['groups'][0], **patch_group}]}, ok=False)
        response = self.export({**payload, 'rows': [{'s14': '11'}]}, ok=False)
        self.assertIn('row 3', response.data['error'])
        self.assertIn('option 11 has no configured column', response.data['error'])
        self.export({**payload, 'rows': [{'s14': '[bad'}]}, ok=False)
        self.export({**payload, 'rows': [{'s14': '[{"code":1}]'}]}, ok=False)

    def test_question_options_zero_and_two_digit_codes_match_whole_tokens(self):
        fixture, payload = self.option_payload()
        payload['database_groups'][0]['options'] = [{'value': 0, 'code': 0, 'label': 'Zero'}, {'value': 11, 'code': 11, 'label': 'Eleven'}]
        payload['rows'] = [{'s14': '11 0'}]
        sheet = self.export(payload)['Database']
        self.assertEqual(sheet['C3'].value, 0)
        self.assertEqual(sheet['D3'].value, 11)
        self.assertEqual(sheet['B3'].value, None)

    def test_dragged_option_and_question_order_preserves_values_and_merged_headers(self):
        fixture, payload = self.option_payload()
        _, columns = prepare_database_groups(payload['database_groups'], payload['selected_headers'], [])
        columns = apply_database_column_order(columns)
        self.assertEqual(columns[6]['order_id'], json.dumps(
            ['option', None, 's14', fixture['groups'][0]['label'], '6', 0], ensure_ascii=False, separators=(',', ':')))
        indexes = [6, 1, 2, 3, 4, 5, 7, 0]
        order = [columns[index]['order_id'] for index in indexes]
        sheet = self.export({**payload, 'database_column_order': order})['Database']
        self.assertEqual([cell.value for cell in sheet[2]][1:8], ['Haleem', 'Quorma', 'Karahi Gosht', 'Biryani', 'Achaar Gosht', 'Nihari', 'None of these'])
        self.assertEqual([cell.value for cell in sheet[3]][1:], [6, 1, None, 3, None, None, None, 'K'])
        self.assertEqual(sheet['I1'].value, 'City')
        self.assertEqual({str(merged) for merged in sheet.merged_cells.ranges}, {'A1:A2', 'B1:H1', 'I1:I2'})
        self.assertEqual(self.saved.call_args.args[2]['database_column_order'], order)
        self.assertEqual(self.archived.call_args.kwargs['payload']['database_column_order'], order)

    def test_database_order_applies_to_plain_and_grouped_outputs_without_external_data(self):
        for groups in ([], self.fixture['groups']):
            with self.subTest(groups=bool(groups)):
                _, columns = prepare_database_groups(groups, self.fixture['headers'], [])
                columns = apply_database_column_order(columns)
                order = [column['order_id'] for column in reversed(columns)]
                sheet = self.export({**self.payload, 'database_groups': groups, 'database_column_order': order})['Database']
                self.assertEqual([cell.value for cell in sheet[1]][1:], [column['label'] for column in reversed(columns)])
        response = self.export({**self.payload, 'database_column_order': ['ok', 7]}, ok=False)
        self.assertIn('list of column identifiers', response.data['error'])


if __name__ == '__main__':
    unittest.main()
