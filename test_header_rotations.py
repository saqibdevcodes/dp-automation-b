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
from api.odk_views import export_odk_excel, get_py_cell_value, normalize_odk_cell_value
from api.database_column_order import apply_database_column_order
from api.header_rotations import align_rotated_columns, prepare_header_rotations, align_sample_rows


class HeaderRotationExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads((Path(__file__).parent / 'test_fixtures/header_rotations.json').read_text(encoding='utf-8'))
        self.payload = {'project_id': 99, 'form_id': 'header_rotations_test',
                        'selected_headers': self.fixture['headers'], 'rows': self.fixture['rows'],
                        'header_rotations': self.fixture['config'], 'database_groups': [], 'banner_cuts': ['city']}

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
        self.assertEqual(response.status_code, 200 if ok else 400, getattr(response, 'data', None))
        if not ok:
            save.assert_not_called()
            archive.assert_not_called()
            return response
        return openpyxl.load_workbook(io.BytesIO(response.content))

    def test_four_rotations_preserve_column_order_values_merges_and_styles(self):
        before = copy.deepcopy(self.payload)
        for direction in ('column_wise', 'row_wise', 'header_only'):
            with self.subTest(direction=direction):
                wb = self.export({**self.payload, 'excel_styling': {'coloringDirection': direction}})
                sheet = wb['Database']
                self.assertEqual([cell.value for cell in sheet[1]][1:], self.fixture['expected_headers'])
                actual = [[str(cell.value) if cell.value is not None else None for cell in row][1:] for row in list(sheet.rows)[1:]]
                self.assertEqual(actual, self.fixture['expected_rows'])
                self.assertFalse(sheet.merged_cells.ranges)
                self.assertEqual(sheet.freeze_panes, 'B2')
                self.assertEqual(self.saved.call_args.args[2]['header_rotations'], self.fixture['config'])
                self.assertEqual(self.archived.call_args.kwargs['payload']['header_rotations'], self.fixture['config'])
        self.assertEqual(self.payload, before)

    def test_tabulation_follows_bubbles_and_shared_questions_keep_correct_bases(self):
        sheet = self.export()['Tabulation']
        codes = {'CITY', 'Q1', 'Q2', 'Q3', 'Q4'}
        rows = list(sheet.rows)
        self.assertEqual([row[1].value for row in rows if row[1].value in codes], [key.upper() for key in self.fixture['expected_keys']])
        self.assertFalse(any(row[1].value in {'Common columns', 'Rotation 1', 'Rotation 2', 'Rotation 3', 'Rotation 4'} for row in rows))
        for index, row in enumerate(rows):
            if row[1].value == 'Q1':
                self.assertEqual(rows[index + 1][3].value, 2)
                self.assertEqual(rows[index + 1][5].value, 1)
                self.assertEqual(rows[index + 1][7].value, 1)

    def test_no_rotations_keeps_single_header_row(self):
        sheet = self.export({**self.payload, 'header_rotations': None})['Database']
        self.assertEqual([cell.value for cell in sheet[1]], ['SR#'] + [header['label'] for header in self.fixture['headers']])
        self.assertEqual(sheet.cell(2, 2).value, 'Karachi')

    def test_dragged_order_keeps_rotation_blocks_and_repeated_columns_separate(self):
        rotations = prepare_header_rotations(self.fixture['config'], self.fixture['headers'])
        columns = apply_database_column_order(align_rotated_columns(self.fixture['headers'], self.fixture['headers'], rotations))
        order = [column['order_id'] for column in reversed(columns)]
        sheet = self.export({**self.payload, 'database_column_order': order})['Database']
        self.assertEqual([cell.value for cell in sheet[1]][1:], [
            'City', 'First question', 'Third question', 'Second question',
            'First question', 'Fourth question', 'Third question', 'Second question'])
        self.assertEqual([cell.value for cell in sheet[2]][1:], ['Karachi', 1, 3, 2, 1, 4, 3, 2])
        self.assertFalse(sheet.merged_cells.ranges)

    def test_incomplete_stale_and_invalid_rotation_assignments_fail_before_saving(self):
        for change, message in (
            (lambda config: config['rotations'][0].update(headers=[]), 'Rotation 1 has no headers'),
            (lambda config: config['rotations'][0]['headers'].append('removed'), 'no longer selected'),
            (lambda config: config['rotations'][0].update(id=2), 'start at 1'),
            (lambda config: config['common_headers'].append('q1'), 'move shared headers'),
        ):
            config = copy.deepcopy(self.fixture['config'])
            change(config)
            with self.subTest(message=message):
                response = self.export({**self.payload, 'header_rotations': config}, ok=False)
                self.assertIn(message, response.data['error'])

    def test_groups_cannot_silently_span_rotation_blocks(self):
        group = {'heading': 'Combined', 'label': 'Combined', 'members': [
            {'key': 'q1', 'label': 'One', 'code': 1}, {'key': 'q2', 'label': 'Two', 'code': 2}]}
        response = self.export({**self.payload, 'tabulation_groups': [group]}, ok=False)
        self.assertIn('span different rotation blocks', response.data['error'])

    def test_product_codes_and_answers_follow_the_product_across_tasting_positions(self):
        payload = {**self.payload, 'banner_cuts': ['city'], 'selected_headers': [
            {'key': 'city', 'label': 'City'}, {'key': 'sample1', 'label': 'First sample'},
            {'key': 'taste1', 'label': 'Taste of first sample'}, {'key': 'sample2', 'label': 'Second sample'},
            {'key': 'taste2', 'label': 'Taste of second sample'}],
            'rows': [{'city': 'A', 'sample1': 'Product A', 'taste1': 5, 'sample2': 'Product B', 'taste2': 2},
                     {'city': 'B', 'sample1': 'Product B', 'taste1': 4, 'sample2': 'Product A', 'taste2': 3},
                     {'city': 'A', 'sample1': 'Product B', 'taste1': 1}],
            'header_rotations': {'common_headers': ['city'], 'rotations': [
                {'id': 1, 'sample_header': 'sample1', 'headers': ['taste1', 'sample1']},
                {'id': 2, 'sample_header': 'sample2', 'headers': ['taste2', 'sample2']}]}}
        config = prepare_header_rotations(payload['header_rotations'], payload['selected_headers'])
        columns = apply_database_column_order(align_rotated_columns(payload['selected_headers'], payload['selected_headers'], config))
        payload['database_column_order'] = [column['order_id'] for column in reversed(columns)]
        wb = self.export(payload)
        db = wb['Database']
        self.assertEqual(list(db.values), [
            ('SR#', 'City', 'First sample', 'Taste of first sample', 'Second sample', 'Taste of second sample'),
            (1, 'A', 'Product A', 5, 'Product B', 2), (2, 'B', 'Product A', 3, 'Product B', 4),
            (3, 'A', None, None, 'Product B', 1)])
        tab = wb['Tabulation']
        section_titles = [tab.cell(merged.min_row, merged.min_col).value for merged in sorted(tab.merged_cells.ranges, key=lambda merged: merged.min_row)
                          if merged.min_col == 2]
        self.assertEqual(section_titles, [])
        self.assertEqual([tab.cell(1, col).value for col in (4, 8, 12)], ['Overall', 'A', 'B'])
        self.assertEqual([tab.cell(2, col).value for col in (4, 6, 8, 10, 12, 14)], ['Product A', 'Product B'] * 3)
        row = next(cell.row for cell in tab['B'] if cell.value == 'Taste of first sample')
        self.assertEqual([tab.cell(row - 1, col).value for col in (4, 6, 8, 10, 12, 14)], [2, 3, 1, 2, 1, 1])
        self.assertEqual([tab.cell(row + i, 3).value for i in range(1, 6)], [1, 2, 3, 4, 5])
        self.assertEqual([tab.cell(row + i, 5).value for i in range(1, 6)], [0, 0, 1, 0, 1])
        self.assertEqual([tab.cell(row + i, 7).value for i in range(1, 6)], [1, 1, 0, 1, 0])
        self.assertEqual(tab.cell(row + 3, 8).value, 0)
        self.assertEqual(tab.cell(row + 3, 12).value, 1)
        self.assertEqual(tab.cell(row + 1, 10).value, 0.5)
        self.assertNotIn('Taste of second sample', [cell.value for cell in tab['B']])
        self.assertFalse(any(isinstance(cell.value, str) and cell.value.startswith('Rotation ')
                             for sheet in wb for row in sheet for cell in row))
        self.assertEqual(self.saved.call_args.args[2]['header_rotations'], payload['header_rotations'])

    def test_entire_answer_block_moves_and_raw_rows_are_unchanged(self):
        config = {'rotations': [
            {'id': 1, 'sample_header': 's1', 'headers': ['s1', 'q1', 'mr1']},
            {'id': 2, 'sample_header': 's2', 'headers': ['s2', 'q2', 'mr2']}]}
        rows = [{'id': 'respondent', 's1': 'QT1', 'q1': 0, 'mr1': '1 11',
                 's2': ' BT2 ', 'q2': 5, 'mr2': '2 7'},
                {'id': 'partial', 's1': 'QT1', 'q1': 2}]
        original = copy.deepcopy(rows)
        aligned, products = align_sample_rows(rows, config, get_py_cell_value, normalize_odk_cell_value)
        self.assertEqual(products, {1: 'BT2', 2: 'QT1'})
        self.assertEqual(aligned, [
            {'id': 'respondent', 's1': 'BT2', 'q1': 5, 'mr1': '2 7', 's2': 'QT1', 'q2': 0, 'mr2': '1 11'},
            {'id': 'partial', 's1': '', 'q1': '', 'mr1': '', 's2': 'QT1', 'q2': 2, 'mr2': ''}])
        self.assertEqual(rows, original)

    def test_ambiguous_product_alignment_fails_before_saving(self):
        payload = {**self.payload, 'header_rotations': {'common_headers': ['city'], 'rotations': [
            {'id': 1, 'sample_header': 'q1', 'headers': ['q1', 'q2']},
            {'id': 2, 'sample_header': 'q3', 'headers': ['q3', 'q4']}]}}
        for rows, message in [
            ([{'q1': 'BT2', 'q2': 5, 'q3': 'BT2', 'q4': 1}], 'multiple tasting positions'),
            ([{'q2': 5, 'q3': 'QT1', 'q4': 1}], 'no product code'),
            ([{'q1': 'BT2', 'q3': 'QT1'}, {'q1': 'OTHER'}], '3 product codes'),
        ]:
            with self.subTest(message=message):
                response = self.export({**payload, 'rows': rows}, ok=False)
                self.assertIn(message, response.data['error'])
        config = copy.deepcopy(payload['header_rotations'])
        config['rotations'][1]['headers'].remove('q4')
        self.assertIn('matching question header', self.export({**payload, 'header_rotations': config,
                      'rows': [{'q1': 'QT1', 'q2': 5, 'q3': 'BT2'}]}, ok=False).data['error'])
        config = copy.deepcopy(payload['header_rotations'])
        config['rotations'][1]['headers'] = ['q3', 'q2']
        self.assertIn('multiple sample blocks', self.export({**payload, 'header_rotations': config}, ok=False).data['error'])

    def test_multiple_responses_tabulate_against_the_aligned_product(self):
        payload = {**self.payload, 'banner_cuts': [], 'selected_headers': [
            {'key': 's1', 'label': 'First sample code'}, {'key': 'mr1', 'label': 'Brands for sample one'},
            {'key': 's2', 'label': 'Second sample code'}, {'key': 'mr2', 'label': 'Brands for sample two'}],
            'header_rotations': {'common_headers': [], 'rotations': [
                {'id': 1, 'sample_header': 's1', 'headers': ['s1', 'mr1']},
                {'id': 2, 'sample_header': 's2', 'headers': ['s2', 'mr2']}]},
            'rows': [{'s1': 'QT1', 'mr1': '1 11', 's2': 'BT2', 'mr2': '2 7'},
                     {'s1': 'BT2', 'mr1': '7', 's2': 'QT1', 'mr2': '11'}]}
        wb = self.export(payload)
        self.assertEqual(list(wb['Database'].values)[1:], [(1, 'BT2', '2 7', 'QT1', '1 11'), (2, 'BT2', 7, 'QT1', 11)])
        tab = wb['Tabulation']
        row = next(cell.row for cell in tab['B'] if cell.value == 'Brands for sample one')
        self.assertEqual([tab.cell(row - 1, col).value for col in (4, 6)], [2, 2])
        self.assertEqual([tab.cell(row + i, 3).value for i in range(1, 5)], [1, 2, 7, 11])
        self.assertEqual([tab.cell(row + i, 5).value for i in range(1, 5)], [0, 1, 2, 0])
        self.assertEqual([tab.cell(row + i, 7).value for i in range(1, 5)], [1, 0, 0, 2])
        self.assertEqual(tab.cell(row + 3, 4).value, 1)
        self.assertNotIn('Brands for sample two', [cell.value for cell in tab['B']])

    def test_missing_or_stale_sample_header_is_rejected(self):
        for sample, message in [('', 'sample / product header'), ('q2', 'assigned headers'), (None, 'assigned headers')]:
            config = copy.deepcopy(self.fixture['config'])
            config['rotations'][0]['sample_header'] = sample
            response = self.export({**self.payload, 'header_rotations': config}, ok=False)
            self.assertIn(message, response.data['error'])

    def test_rotation_suffixes_match_questions_with_different_order_and_counts(self):
        headers = [{'key': key, 'label': key} for key in
                   ['s1', 'group1/Q2_r1', 'group1/Q1_r1', 'extra_r1', 's2', 'group2/Q1_r2', 'group2/Q2_r2']]
        payload = {**self.payload, 'banner_cuts': [], 'selected_headers': headers,
                   'header_rotations': {'common_headers': [], 'rotations': [
                       {'id': 1, 'sample_header': 's1', 'headers': [h['key'] for h in headers[:4]]},
                       {'id': 2, 'sample_header': 's2', 'headers': [h['key'] for h in headers[4:]]}]},
                   'rows': [
                       {'s1': 'BT2', 'group1/Q1_r1': 1, 'group1/Q2_r1': 2, 'extra_r1': 'Extra for BT2',
                        's2': 'QT1', 'group2/Q1_r2': 11, 'group2/Q2_r2': 12},
                       {'s1': 'QT1', 'group1/Q1_r1': 3, 'group1/Q2_r1': 4,
                        's2': 'BT2', 'group2/Q1_r2': 13, 'group2/Q2_r2': 14}]}
        before = copy.deepcopy(payload)
        wb = self.export(payload)
        self.assertEqual(list(wb['Database'].values)[1:], [
            (1, 'BT2', 2, 1, 'Extra for BT2', 'QT1', 11, 12),
            (2, 'BT2', 14, 13, None, 'QT1', 3, 4)])
        tab = wb['Tabulation']
        for label, expected in [('group1/Q1', [1, 3, 11, 13]), ('group1/Q2', [2, 4, 12, 14])]:
            row = next(c.row for c in tab['B'] if c.value == label)
            self.assertEqual([tab.cell(row - 1, col).value for col in (4, 6)], [2, 2])
            self.assertEqual([tab.cell(row + i, 3).value for i in range(1, 5)], expected)
            self.assertEqual([tab.cell(row + i, 5).value for i in range(1, 5)], [1, 0, 0, 1])
            self.assertEqual([tab.cell(row + i, 7).value for i in range(1, 5)], [0, 1, 1, 0])
        self.assertEqual(payload, before)

    def test_duplicate_question_identity_is_rejected(self):
        config = {'rotations': [
            {'id': 1, 'sample_header': 's1', 'headers': ['s1', 'Q1_r1', 'Q1_r2']},
            {'id': 2, 'sample_header': 's2', 'headers': ['s2', 'Q1_r3']}]}
        with self.assertRaisesRegex(ValueError, 'one header per question'):
            align_sample_rows([], config, get_py_cell_value, normalize_odk_cell_value)

    def test_sample_columns_match_reference_cuts_and_keep_independent_metrics(self):
        headers = [{'key': key, 'label': label} for key, label in [
            ('city', 'City'), ('age', 'Age'), ('s1', 'First sample code'),
            ('Q1_r1', 'Overall liking'), ('Q2_r1', 'Recommendation'),
            ('s2', 'Second sample code'), ('Q2_r2', 'Recommendation'), ('Q1_r2', 'Overall liking')]]
        payload = {**self.payload, 'selected_headers': headers, 'banner_cuts': ['city', 'age'],
                   'header_rotations': {'common_headers': ['city', 'age'], 'rotations': [
                       {'id': 1, 'sample_header': 's1', 'headers': ['s1', 'Q1_r1', 'Q2_r1']},
                       {'id': 2, 'sample_header': 's2', 'headers': ['s2', 'Q2_r2', 'Q1_r2']}]},
                   'custom_codebook': {
                       's1': {'BT2': 'Shan Shahi Haleem', 'QT1': 'NFL Daigi Haleem'},
                       's2': {'BT2': 'Shan Shahi Haleem', 'QT1': 'NFL Daigi Haleem'},
                       'Q1_r2': {str(i): f'Rating {i}' for i in range(1, 6)},
                       'Q2_r1': {str(i): f'Score {i}' for i in range(11)}},
                   'cut_ranges': {'age': [
                       {'code': 1, 'label': 'Young', 'min': 18, 'max': 32},
                       {'code': 2, 'label': 'Older', 'min': 33, 'max': 50},
                       {'code': 3, 'label': 'Unobserved', 'min': 51, 'max': 60}]},
                   'rows': [
                       {'city': 'Karachi', 'age': 20, 's1': 'BT2', 'Q1_r1': 1, 'Q2_r1': 0,
                        's2': 'QT1', 'Q1_r2': 5, 'Q2_r2': 10},
                       {'city': 'Lahore', 'age': 40, 's1': 'QT1', 'Q1_r1': 3, 'Q2_r1': 9,
                        's2': 'BT2', 'Q1_r2': 3, 'Q2_r2': 10}]}
        for styling in ('column_wise', 'row_wise', 'header_only'):
            with self.subTest(styling=styling):
                tab = self.export({**payload, 'excel_styling': {'coloringDirection': styling}})['Tabulation']
                self.assertEqual([tab.cell(1, col).value for col in (4, 8, 12, 16, 20, 24)],
                                 ['Overall', 'Karachi', 'Lahore', 'Young', 'Older', 'Unobserved'])
                self.assertEqual([tab.cell(2, col).value for col in (4, 6, 8, 10)],
                                 ['BT2\nShan Shahi Haleem', 'QT1\nNFL Daigi Haleem'] * 2)
                self.assertEqual(sum(c.value == 'Q1' for c in tab['B']), 1)
                self.assertEqual(sum(c.value == 'Q2' for c in tab['B']), 1)
                row = next(c.row for c in tab['B'] if c.value == 'Overall liking')
                self.assertEqual([tab.cell(row - 1, col).value for col in (4, 6, 24, 26)], [2, 2, 0, 0])
                self.assertEqual([tab.cell(row + i, 3).value for i in range(1, 6)], [1, 2, 3, 4, 5])
                self.assertEqual([tab.cell(row + 2, col).value for col in (5, 7)], [0, 0])
                self.assertEqual([tab.cell(row + 5, col).value for col in (6, 10, 12, 14)], [0.5, 1, 0, 0])
                self.assertEqual(tab.max_column, 27)
                self.assertEqual([tab.cell(row, col).value for col in range(4, 28)], ['%', '#'] * 12)
                mean_row = next(c.row for c in tab['B'] if c.value == 'Mean')
                self.assertEqual([tab.cell(mean_row, col).value for col in (4, 6, 8, 10, 24, 26)], [2, 4, 1, 5, 0, 0])
                top_row = next(c.row for c in tab['B'] if c.value == 'Top 2 boxes')
                self.assertEqual([tab.cell(top_row, col).value for col in (4, 6)], [0, 0.5])
                nps_row = next(c.row for c in tab['B'] if c.value == 'Net Promoter Score (NPS)')
                self.assertEqual([tab.cell(nps_row, col).value for col in (4, 6)], [0, 1])
                common_row = next(c.row for c in tab['B'] if c.value == 'City')
                self.assertEqual(tab.cell(common_row - 1, 4).value, 2)
                self.assertIsNone(tab.cell(common_row - 1, 6).value)
                self.assertEqual(tab.freeze_panes, 'D3')

        empty = self.export({**payload, 'rows': []})['Tabulation']
        row = next(c.row for c in empty['B'] if c.value == 'Overall liking')
        self.assertEqual([empty.cell(row - 1, col).value for col in (4, 6)], [0, 0])
        self.assertEqual([empty.cell(row + 1, col).value for col in (4, 5, 6, 7)], [0, 0, 0, 0])


if __name__ == '__main__':
    unittest.main()
