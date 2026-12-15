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
from api.odk_views import export_odk_excel, parse_survey_definition_file, parse_xform_xml_definition


class TabulationChoiceTests(unittest.TestCase):
    def export(self, payload, survey_choices=None, question_types=None):
        payload = {'project_id': 99, 'form_id': 'complete_choices_test', **payload}
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.FORM_QUESTIONNAIRE_CACHE', {
            '99_complete_choices_test': {'choices': survey_choices or {}, 'question_types': question_types or {}}
        }), patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views.save_form_settings'), \
             patch('api.odk_views._save_project_exported_file'), \
             contextlib.redirect_stdout(io.StringIO()):
            response = export_odk_excel(request)
        self.assertEqual(response.status_code, 200)
        return openpyxl.load_workbook(io.BytesIO(response.content))

    def test_mixed_single_and_multiple_answers_count_each_code_per_respondent(self):
        answers = ['1 11 7', '1 2', '1 7', '1 7 9', '1 9', '2 1',
                   '2 7 11', '7 1', '7 11', '7 11 9', '1', '11', '1 1 11', None]
        wb = self.export({
            'selected_headers': [{'key': 'group/S22', 'label': 'Detergents'},
                                 {'key': 'segment', 'label': 'Segment'}],
            # Also exercise old saved codebooks containing combined codes.
            'custom_codebook': {'s22': {**{str(i): f'Brand {i}' for i in range(1, 12)},
                                       '786': 'Other', '1 11 7': '1 11 7'}},
            'rows': [{'group/S22': answer, 'segment': 'A' if i < 5 else 'B'}
                     for i, answer in enumerate(answers)],
            'banner_cuts': ['segment'],
        })
        ws = wb['Tabulation']
        q_row = next(c.row for c in ws['B'] if c.value == 'Detergents')
        self.assertEqual(ws.cell(q_row - 1, 4).value, 13)
        self.assertEqual(ws.cell(q_row - 1, 6).value, 5)
        self.assertEqual(ws.cell(q_row - 1, 8).value, 8)
        expected = {1: 9, 2: 3, 7: 7, 9: 3, 11: 6}
        expected_a = {1: 5, 2: 1, 7: 3, 9: 2, 11: 1}
        for i, code in enumerate([*range(1, 12), 786], start=q_row + 1):
            self.assertEqual(ws.cell(i, 3).value, code)
            count = expected.get(code, 0)
            count_a = expected_a.get(code, 0)
            self.assertEqual(ws.cell(i, 5).value, count)
            self.assertAlmostEqual(ws.cell(i, 4).value, count / 13)
            self.assertEqual(ws.cell(i, 7).value, count_a)
            self.assertEqual(ws.cell(i, 9).value, count - count_a)
            self.assertAlmostEqual(ws.cell(i, 6).value, count_a / 5)
            self.assertAlmostEqual(ws.cell(i, 8).value, (count - count_a) / 8)
        self.assertNotIn('1 11 7', [c.value for c in ws['B']])
        self.assertEqual(wb['Database'].cell(2, 2).value, '1 11 7')

    def test_typed_text_codes_lists_blanks_and_no_rating_summaries(self):
        ws = self.export({
            'selected_headers': [{'key': 'group/q', 'label': 'Brands'}],
            'rows': [{'group/q': value} for value in ['a', ' a\tb a ', ['b', 'c', 'b'], [], None]],
            'custom_codebook': {'q': {'a': 'Alpha', 'b': 'Beta', 'c': 'Gamma', 'd': 'Delta', 'e': 'Epsilon'}},
        }, question_types={'q': 'select_multiple brands'})['Tabulation']
        q_row = next(c.row for c in ws['B'] if c.value == 'Brands')
        self.assertEqual(ws.cell(q_row - 1, 4).value, 3)
        self.assertEqual([ws.cell(q_row + i, 5).value for i in range(1, 6)], [2, 2, 1, 0, 0])
        self.assertNotIn('Mean', [c.value for c in ws['B']])

        ws = self.export({
            'selected_headers': [{'key': 'q', 'label': 'Brands', 'type': 'select_multiple'}],
            'rows': [{'q': '1 2'}, {'q': 1}],
            'custom_codebook': {'q': {str(i): f'Brand {i}' for i in range(1, 6)}},
        })['Tabulation']
        self.assertNotIn('Mean', [c.value for c in ws['B']])

    def test_single_select_and_free_text_are_preserved(self):
        for question_type, answer in [('select_one codes', '1 11'), ('text', 'New York'), ('string', 'New York')]:
            with self.subTest(question_type=question_type):
                ws = self.export({
                    'selected_headers': [{'key': 'q', 'label': 'Answer', 'type': question_type}],
                    'rows': [{'q': answer}],
                })['Tabulation']
                self.assertEqual(next(c.row for c in ws['C'] if c.value == answer), 8)

    def test_questionnaire_parsers_retain_selection_types(self):
        xml = b'''<html><body>
          <select ref="/data/group/q"><label>Brands</label></select>
          <select1 ref="/data/single"><label>One</label></select1>
        </body></html>'''
        parsed = parse_xform_xml_definition(xml)
        self.assertEqual(parsed['question_types']['q'], 'select_multiple')
        self.assertEqual(parsed['question_types']['single'], 'select_one')

        wb = openpyxl.Workbook()
        survey = wb.active
        survey.title = 'survey'
        survey.append(['type', 'name', 'label'])
        survey.append(['select_multiple brands', 'group/q', 'Brands'])
        stream = io.BytesIO()
        wb.save(stream)
        stream.seek(0)
        parsed = parse_survey_definition_file(stream, 'form.xlsx')
        self.assertEqual(parsed['question_types']['q'], 'select_multiple brands')

    def test_s7_to_s11_keep_unselected_questionnaire_choices(self):
        observed = {
            's7': [2, 3, 4, 5, 6, 7],
            's8': [3, 4, 5, 6, 7],
            's9': [5, 6, 7, 8, 9, 10, 12, 13, 14],
            's10': [3, 4, 5, 6, 7, 8, 9, 10, 11],
            's11': list(range(1, 13)),
        }
        choices = {
            key: [{'code': code, 'label': f'{key} choice {code}'} for code in range(1, 8 if key in ('s7', 's8') else 15)]
            for key in observed
        }
        rows = [{key: values[i] for key, values in observed.items() if i < len(values)}
                for i in range(max(map(len, observed.values())))]
        wb = self.export({
            'selected_headers': [{'key': key, 'label': key.upper()} for key in observed],
            'rows': rows,
        }, survey_choices=choices)
        ws = wb['Tabulation']
        for key, definitions in choices.items():
            with self.subTest(question=key):
                option_rows = [cell.row for cell in ws['B'] if str(cell.value).startswith(f'{key} choice ')]
                self.assertEqual([ws.cell(r, 3).value for r in option_rows], [ch['code'] for ch in definitions])
                for r in option_rows:
                    code = ws.cell(r, 3).value
                    count = int(code in observed[key])
                    self.assertEqual(ws.cell(r, 5).value, count)
                    self.assertAlmostEqual(ws.cell(r, 4).value, count / len(observed[key]))
        self.assertEqual([wb['Database'].cell(i + 2, 2).value for i in range(6)], observed['s7'])

    def test_dictionary_aliases_zero_nonconsecutive_codes_and_unknown_responses(self):
        for definitions in (
            {'0.0': 'Zero', '2': 'Two', '9': 'Nine'},
            [{'code': '0.0', 'label': 'Zero'}, {'code': 2, 'label': 'Two'},
             {'code': 9, 'label': 'Nine'}, {'code': '2.0', 'label': 'Two'}],
        ):
            with self.subTest(definitions=definitions):
                ws = self.export({
                    'selected_headers': [{'key': 'group/S7', 'label': 'Education'}],
                    'custom_codebook': {'s7': definitions},
                    'rows': [{'group/S7': '2.0'}, {'group/S7': 12}],
                })['Tabulation']
                option_rows = [r for r in range(1, ws.max_row + 1) if ws.cell(r, 3).value is not None]
                self.assertEqual([ws.cell(r, 3).value for r in option_rows], [0, 2, 9, 12])
                self.assertEqual([ws.cell(r, 5).value for r in option_rows], [0, 1, 0, 1])
                self.assertEqual([ws.cell(r, 2).value for r in option_rows[:3]], ['Zero', 'Two', 'Nine'])

    def test_missing_answers_have_zero_bases_and_zero_counts(self):
        for rows in ([], [{'segment': 'A'}, {'segment': 'A', 'q': None}]):
            with self.subTest(rows=rows):
                ws = self.export({
                    'selected_headers': [{'key': 'q', 'label': 'Unanswered question'},
                                         {'key': 'segment', 'label': 'Segment'}],
                    'custom_codebook': {'q': {'1': 'First', '2': 'Second'}},
                    'banner_cuts': ['segment'],
                    'rows': rows,
                })['Tabulation']
                r = next(c.row for c in ws['B'] if c.value == 'Unanswered question')
                self.assertEqual(ws.cell(r - 1, 4).value, 0)
                for option_row in (r + 1, r + 2):
                    self.assertEqual(ws.cell(option_row, 4).value, 0)
                    self.assertEqual(ws.cell(option_row, 5).value, 0)
                if rows:
                    self.assertEqual(ws.cell(r - 1, 6).value, 0)
                    self.assertEqual(ws.cell(r + 1, 7).value, 0)

    def test_sparse_scale_keeps_summaries_and_valid_cut_bases(self):
        ws = self.export({
            'selected_headers': [{'key': 'q', 'label': 'Sparse scale'},
                                 {'key': 'segment', 'label': 'Segment'}],
            'custom_codebook': {'q': [{'code': i, 'label': f'Rating {i}'} for i in range(1, 8)]},
            'rows': [{'q': 2, 'segment': 'A'}, {'q': 2, 'segment': 'A'}, {'segment': 'B'}],
            'banner_cuts': ['segment'],
        })['Tabulation']
        r = next(c.row for c in ws['B'] if c.value == 'Sparse scale')
        self.assertEqual(ws.cell(r - 1, 4).value, 2)
        self.assertEqual(ws.cell(r - 1, 6).value, 2)
        self.assertEqual(ws.cell(r - 1, 8).value, 0)
        summaries = {c.value: c.row for c in ws['B'] if c.value in ('Mean', 'Top 2 boxes', 'Top 3 boxes')}
        for label, expected in [('Mean', 2), ('Top 2 boxes', 0), ('Top 3 boxes', 0)]:
            self.assertEqual(ws.cell(summaries[label], 4).value, expected)
            self.assertEqual(ws.cell(summaries[label], 6).value, expected)
            self.assertEqual(ws.cell(summaries[label], 8).value, 0)

    def test_explicit_codebooks_are_not_dropped_by_free_text_category_limit(self):
        ws = self.export({
            'selected_headers': [{'key': 'q', 'label': 'Many defined choices'}],
            'custom_codebook': {'q': [{'code': i, 'label': f'Choice {i}'} for i in range(1, 46)]},
            'rows': [{'q': 5}],
        })['Tabulation']
        self.assertEqual(sum(str(c.value).startswith('Choice ') for c in ws['B']), 45)


if __name__ == '__main__':
    unittest.main()
