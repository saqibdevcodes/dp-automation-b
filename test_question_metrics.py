import io
import os
import unittest
from unittest.mock import patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()

import openpyxl
from rest_framework.test import APIClient, APIRequestFactory
from api.header_translation import normalize_jar_midpoint_label
from api.odk_views import FORM_QUESTIONNAIRE_CACHE, export_odk_excel


class QuestionSummaryMetricsTests(unittest.TestCase):
    def _export(self, payload):
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings'):
            response = export_odk_excel(request)
        self.assertEqual(response.status_code, 200)
        return openpyxl.load_workbook(io.BytesIO(response.content))['Tabulation']

    def _find_block_rows(self, ws, question_label):
        q_row = next(r for r in range(1, ws.max_row + 1) if ws.cell(r, 2).value == question_label)
        rows = []
        r = q_row + 1
        while r <= ws.max_row:
            val = ws.cell(r, 2).value
            next_val = ws.cell(r + 1, 2).value if r + 1 <= ws.max_row else None
            # Stop when reaching the next question block (Code followed by Base)
            if val and next_val == 'Base':
                break
            if val is not None:
                rows.append((r, str(val), ws.cell(r, 4).value))
            r += 1
        return rows

    def test_auto_metrics_for_5pt_7pt_and_0_to_10_nps(self):
        # 5-point scale (1..5), 7-point scale (1..7), and 0-10 NPS scale (0..10)
        rows = [
            {'seg': 'A', 'q5': 1, 'q7': 1, 'qnps': 0},
            {'seg': 'A', 'q5': 2, 'q7': 2, 'qnps': 1},
            {'seg': 'A', 'q5': 3, 'q7': 3, 'qnps': 2},
            {'seg': 'A', 'q5': 4, 'q7': 4, 'qnps': 3},
            {'seg': 'A', 'q5': 5, 'q7': 5, 'qnps': 4},
            {'seg': 'B', 'q5': 4, 'q7': 6, 'qnps': 5},
            {'seg': 'B', 'q5': 5, 'q7': 7, 'qnps': 6},
            {'seg': 'B', 'q5': 5, 'q7': 7, 'qnps': 7},
            {'seg': 'B', 'q5': 4, 'q7': 6, 'qnps': 8},
            {'seg': 'B', 'q5': 5, 'q7': 5, 'qnps': 9},
            {'seg': 'B', 'q5': 5, 'q7': 7, 'qnps': 10},
        ]
        payload = {
            'form_id': 'auto_scale_metrics_test',
            'selected_headers': [
                {'key': 'seg', 'label': 'Segment'},
                {'key': 'q5', 'label': 'Five Point Question'},
                {'key': 'q7', 'label': 'Seven Point Question'},
                {'key': 'qnps', 'label': 'NPS Question'},
            ],
            'rows': rows,
            'banner_cuts': ['seg'],
        }
        ws = self._export(payload)

        # 5-point: Mean and Top 2 boxes (codes 4,5 -> 8/11)
        q5_rows = self._find_block_rows(ws, 'Five Point Question')
        q5_dict = {lbl: val for _, lbl, val in q5_rows}
        self.assertAlmostEqual(q5_dict['Mean'], round(43 / 11, 2), places=2)
        self.assertAlmostEqual(q5_dict['Top 2 boxes'], 8 / 11, places=4)
        self.assertNotIn('Top 3 boxes', q5_dict)
        self.assertNotIn('Net Promoter Score (NPS)', q5_dict)

        # 7-point: Mean, Top 2 boxes (6,7 -> 5/11), and Top 3 boxes (5,6,7 -> 7/11)
        q7_rows = self._find_block_rows(ws, 'Seven Point Question')
        q7_dict = {lbl: val for _, lbl, val in q7_rows}
        self.assertAlmostEqual(q7_dict['Mean'], round(53 / 11, 2), places=2)
        self.assertAlmostEqual(q7_dict['Top 2 boxes'], 5 / 11, places=4)
        self.assertAlmostEqual(q7_dict['Top 3 boxes'], 7 / 11, places=4)

        # 0-10: NPS breakdown (Detractors 0..6 = 7/11, Passive 7..8 = 2/11, Promoter 9..10 = 2/11, NPS = -5/11)
        qnps_rows = self._find_block_rows(ws, 'NPS Question')
        qnps_dict = {lbl: val for _, lbl, val in qnps_rows}
        self.assertAlmostEqual(qnps_dict['Detractors'], 7 / 11, places=4)
        self.assertAlmostEqual(qnps_dict['Passive'], 2 / 11, places=4)
        self.assertAlmostEqual(qnps_dict['Promoter'], 2 / 11, places=4)
        self.assertAlmostEqual(qnps_dict['Net Promoter Score (NPS)'], (2 - 7) / 11, places=4)
        self.assertNotIn('Mean', qnps_dict)

    def test_per_question_user_metric_overrides(self):
        rows = [
            {'city': 1, 'q7': 1, 'qnps': 0},
            {'city': 2, 'q7': 2, 'qnps': 5},
            {'city': 3, 'q7': 3, 'qnps': 7},
            {'city': 4, 'q7': 4, 'qnps': 9},
            {'city': 5, 'q7': 5, 'qnps': 10},
            {'city': 1, 'q7': 6, 'qnps': 10},
            {'city': 2, 'q7': 7, 'qnps': 8},
        ]
        payload = {
            'form_id': 'override_metrics_test',
            'selected_headers': [
                {'key': 'city', 'label': 'City Nominal'},
                {'key': 'q7', 'label': 'Seven Point Custom'},
                {'key': 'qnps', 'label': 'NPS With Mean'},
            ],
            'rows': rows,
            'banner_cuts': [],
            'question_metrics': {
                'city': [],            # Disable Mean/Top2 on nominal 1..5 cities
                'q7': ['top3'],        # Only Top 3 boxes on 7-point
                'qnps': ['mean', 'nps'],
            },
        }
        ws = self._export(payload)

        city_dict = {lbl: val for _, lbl, val in self._find_block_rows(ws, 'City Nominal')}
        self.assertNotIn('Mean', city_dict)
        self.assertNotIn('Top 2 boxes', city_dict)

        q7_dict = {lbl: val for _, lbl, val in self._find_block_rows(ws, 'Seven Point Custom')}
        self.assertNotIn('Mean', q7_dict)
        self.assertNotIn('Top 2 boxes', q7_dict)
        self.assertAlmostEqual(q7_dict['Top 3 boxes'], 3 / 7, places=4)

        qnps_dict = {lbl: val for _, lbl, val in self._find_block_rows(ws, 'NPS With Mean')}
        self.assertAlmostEqual(qnps_dict['Mean'], round(49 / 7, 2), places=2)
        self.assertAlmostEqual(qnps_dict['Promoter'], 3 / 7, places=4)
        self.assertAlmostEqual(qnps_dict['Detractors'], 2 / 7, places=4)
        self.assertAlmostEqual(qnps_dict['Net Promoter Score (NPS)'], (3 - 2) / 7, places=4)

    def test_jar_midpoint_normalized_to_just_right_while_likert_midpoint_preserved(self):
        FORM_QUESTIONNAIRE_CACHE['99_jar_test'] = {
            'labels': {'jar_5': 'Time Taken', 'jar_7': 'Saltiness', 'lik_5': 'Overall Liking'},
            'choices': {
                'jar_5': [
                    {'code': 1, 'label': 'It took very little'},
                    {'code': 2, 'label': 'Something less'},
                    {'code': 3, 'label': 'Perfectly fitting'},
                    {'code': 4, 'label': 'It took a little longer'},
                    {'code': 5, 'label': 'Too much'},
                ],
                'jar_7': [
                    {'code': 1, 'label': 'Much too weak'},
                    {'code': 2, 'label': 'Moderately weak'},
                    {'code': 3, 'label': 'Slightly weak'},
                    {'code': 4, 'label': 'Perfectly appropriate'},
                    {'code': 5, 'label': 'Slightly strong'},
                    {'code': 6, 'label': 'Moderately strong'},
                    {'code': 7, 'label': 'Much too strong'},
                ],
                'lik_5': [
                    {'code': 1, 'label': 'Disliked very much'},
                    {'code': 2, 'label': 'Disliked'},
                    {'code': 3, 'label': 'Neither liked nor disliked'},
                    {'code': 4, 'label': 'Liked'},
                    {'code': 5, 'label': 'Liked very much'},
                ],
            },
        }
        try:
            payload = {
                'project_id': 99,
                'form_id': 'jar_test',
                'selected_headers': [
                    {'key': 'jar_5', 'label': 'Time Taken'},
                    {'key': 'jar_7', 'label': 'Saltiness'},
                    {'key': 'lik_5', 'label': 'Overall Liking'},
                ],
                'rows': [
                    {'jar_5': 1, 'jar_7': 1, 'lik_5': 1},
                    {'jar_5': 2, 'jar_7': 2, 'lik_5': 2},
                    {'jar_5': 3, 'jar_7': 3, 'lik_5': 3},
                    {'jar_5': 4, 'jar_7': 4, 'lik_5': 4},
                    {'jar_5': 5, 'jar_7': 5, 'lik_5': 5},
                    {'jar_5': 3, 'jar_7': 6, 'lik_5': 3},
                    {'jar_5': 3, 'jar_7': 7, 'lik_5': 4},
                ],
                'banner_cuts': ['jar_5'],
            }
            ws = self._export(payload)

            jar5_dict = {lbl: val for _, lbl, val in self._find_block_rows(ws, 'Time Taken')}
            self.assertIn('Just Right', jar5_dict)
            self.assertNotIn('Perfectly fitting', jar5_dict)

            jar7_dict = {lbl: val for _, lbl, val in self._find_block_rows(ws, 'Saltiness')}
            self.assertIn('Just Right', jar7_dict)
            self.assertNotIn('Perfectly appropriate', jar7_dict)

            lik5_dict = {lbl: val for _, lbl, val in self._find_block_rows(ws, 'Overall Liking')}
            self.assertIn('Neither liked nor disliked', lik5_dict)
            self.assertNotIn('Just Right', lik5_dict)

            # Banner cut sub-headers for jar_5 should also show 'Just Right'
            banner_sublabels = [cell.value for cell in ws[2][5:] if cell.value]
            self.assertIn('Just Right', banner_sublabels)
            self.assertNotIn('Perfectly fitting', banner_sublabels)

            # Translation endpoint turns Urdu JAR midpoint (and Google-style 'Perfectly appropriate') into 'Just Right'
            client = APIClient()
            with patch('api.header_translation._translate_via_google', return_value='Perfectly fitting'), \
                 patch('api.header_translation._translate_via_mymemory', return_value=''):
                res = client.post(
                    '/api/odk/translate-headers/',
                    {
                        'project_id': 99,
                        'form_id': 'jar_test',
                        'headers': [
                            {'key': 'resp::jar_5::3', 'text': 'بالکل ٹھیک بیٹھنا', 'question_key': 'jar_5', 'code': 3},
                            {'key': 'resp::lik_5::3', 'text': 'نہ پسند نہ ناپسند', 'question_key': 'lik_5', 'code': 3},
                        ],
                    },
                    format='json',
                )
            self.assertEqual(res.status_code, 200)
            sugs = res.json()['suggestions']
            self.assertEqual(sugs['resp::jar_5::3']['suggestion'], 'Just Right')
            self.assertEqual(sugs['resp::lik_5::3']['suggestion'], 'Neither liked nor disliked')
            self.assertEqual(normalize_jar_midpoint_label('Perfectly fitting', 3, [1, 2, 3, 4, 5]), 'Just Right')
        finally:
            FORM_QUESTIONNAIRE_CACHE.pop('99_jar_test', None)


if __name__ == '__main__':
    unittest.main()

