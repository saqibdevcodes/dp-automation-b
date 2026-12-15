import io
import os
import unittest
from unittest.mock import patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()

import openpyxl
from rest_framework.test import APIClient, APIRequestFactory
from api.header_translation import (
    _PROVIDER_COOLDOWN_UNTIL,
    _TRANSLATION_CACHE,
    _translate_via_clients5_batch,
    contains_urdu,
    suggest_english_header,
    translate_headers_batch,
)
from api.odk_views import (
    FORM_QUESTIONNAIRE_CACHE,
    export_odk_excel,
    parse_survey_definition_file,
    parse_xform_xml_definition,
    translate_headers,
)


class HeaderTranslationAndCustomizationTests(unittest.TestCase):
    def tearDown(self):
        FORM_QUESTIONNAIRE_CACHE.pop('99_urdu_test_form', None)

    def test_urdu_detection_and_offline_glossary(self):
        self.assertTrue(contains_urdu('آپ کی عمر کیا ہے؟'))
        self.assertTrue(contains_urdu('ماہانہ آمدنی'))
        self.assertFalse(contains_urdu('Monthly Income'))

        res_urdu = suggest_english_header('ماہانہ آمدنی', key='income', allow_network=False)
        self.assertTrue(res_urdu['is_urdu'])
        self.assertEqual(res_urdu['suggestion'], 'Monthly Income')
        self.assertEqual(res_urdu['source'], 'glossary')

        res_en = suggest_english_header('City', key='city', allow_network=False)
        self.assertFalse(res_en['is_urdu'])
        self.assertEqual(res_en['suggestion'], '')

    def test_questionnaire_english_labels_take_priority_in_translation_endpoint(self):
        xform_xml = """<?xml version="1.0"?>
        <h:html xmlns:h="http://www.w3.org/1999/xhtml" xmlns:jr="http://openrosa.org/javarosa">
          <h:head>
            <model>
              <itext>
                <translation lang="Urdu (ur)" default="true()">
                  <text id="/data/q1:label"><value>آپ کی ماہانہ آمدنی کتنی ہے؟</value></text>
                </translation>
                <translation lang="English (en)">
                  <text id="/data/q1:label"><value>What is your monthly household income?</value></text>
                </translation>
              </itext>
            </model>
          </h:head>
          <h:body>
            <input ref="/data/q1"><label ref="jr:itext('/data/q1:label')"/></input>
          </h:body>
        </h:html>"""
        parsed = parse_xform_xml_definition(xform_xml, filename='urdu_form.xml')
        self.assertEqual(parsed['labels'].get('q1'), 'آپ کی ماہانہ آمدنی کتنی ہے؟')
        self.assertEqual(parsed['english_labels'].get('q1'), 'What is your monthly household income?')

        FORM_QUESTIONNAIRE_CACHE['99_urdu_test_form'] = parsed
        request = APIRequestFactory().post(
            '/api/odk/translate-headers/',
            {
                'project_id': 99,
                'form_id': 'urdu_test_form',
                'headers': [
                    {'key': 'q1', 'text': 'آپ کی ماہانہ آمدنی کتنی ہے؟'},
                    {'key': 'city', 'text': 'شہر'},
                    {'key': 'gender', 'text': 'Gender'},
                ],
            },
            format='json',
        )
        with patch('api.header_translation._translate_via_google', return_value=''), \
             patch('api.header_translation._translate_via_mymemory', return_value=''):
            response = translate_headers(request)

        self.assertEqual(response.status_code, 200)
        sugs = response.data['suggestions']
        self.assertEqual(sugs['q1']['suggestion'], 'What is your monthly household income?')
        self.assertEqual(sugs['q1']['source'], 'questionnaire_en')
        self.assertEqual(sugs['city']['suggestion'], 'City')
        self.assertTrue(sugs['city']['is_urdu'])
        self.assertFalse(sugs['gender']['is_urdu'])
        self.assertEqual(sugs['gender']['suggestion'], '')

    def test_custom_header_labels_override_survey_labels_in_both_excel_sheets(self):
        FORM_QUESTIONNAIRE_CACHE['99_urdu_test_form'] = {
            'labels': {'q1': 'آپ کی رائے', 'city': 'شہر'},
            'choices': {},
        }
        payload = {
            'project_id': 99,
            'form_id': 'urdu_test_form',
            'selected_headers': [
                {'key': 'city', 'label': 'شہر'},
                {'key': 'q1', 'label': 'آپ کی رائے'},
            ],
            'custom_header_labels': {
                'city': 'Respondent City',
                'q1': 'Customer Opinion',
                'region': 'Sales Region',
            },
            'rows': [
                {'city': 'Karachi', 'q1': 'Good', 'id': 'r1'},
                {'city': 'Lahore', 'q1': 'Great', 'id': 'r2'},
            ],
            'banner_cuts': ['city', 'region'],
            'outsource_data': {
                'comparison_mode': 'sub_vs_upload',
                'match_key_a': 'id',
                'match_key_b': 'id',
                'rows': [
                    {'id': 'r1', 'region': 'South'},
                    {'id': 'r2', 'region': 'Central'},
                ],
                'selected_cuts': [{'key': 'region', 'label': 'Region'}],
            },
        }
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings'):
            response = export_odk_excel(request)

        self.assertEqual(response.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(response.content))

        # Sheet 1 (Database) column headers reflect custom labels (overriding Urdu survey_labels & outsource default)
        ws_db = wb['Database']
        db_headers = [ws_db.cell(1, c).value for c in range(1, ws_db.max_column + 1)]
        self.assertEqual(db_headers, ['SR#', 'Respondent City', 'Customer Opinion', 'Sales Region'])

        # Sheet 2 (Tabulation) top banner cut titles reflect custom labels
        ws_tab = wb['Tabulation']
        top_banner_titles = [cell.value for cell in ws_tab[1][5:] if cell.value]
        self.assertEqual(top_banner_titles, ['Respondent City', 'Sales Region'])

        # Sheet 2 (Tabulation) vertical question block titles reflect custom labels
        question_titles = [ws_tab.cell(r, 2).value for r in range(1, ws_tab.max_row + 1) if ws_tab.cell(r, 2).value]
        self.assertIn('Respondent City', question_titles)
        self.assertIn('Customer Opinion', question_titles)
        self.assertIn('Sales Region', question_titles)
        self.assertNotIn('آپ کی رائے', question_titles)
        self.assertNotIn('شہر', question_titles)

    def test_xlsform_multilingual_columns_and_translate_route(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'survey'
        ws.append(['type', 'name', 'label::Urdu (ur)', 'label::English (en)'])
        ws.append(['text', 'q_name', 'آپ کا نام', 'Respondent Full Name'])
        ws.append(['integer', 'q_age', 'عمر', 'Respondent Age'])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        parsed = parse_survey_definition_file(buf, filename='multilingual.xlsx')
        self.assertEqual(parsed['labels'].get('q_name'), 'آپ کا نام')
        self.assertEqual(parsed['english_labels'].get('q_name'), 'Respondent Full Name')
        self.assertEqual(parsed['english_labels'].get('q_age'), 'Respondent Age')

        FORM_QUESTIONNAIRE_CACHE['99_urdu_test_form'] = parsed
        client = APIClient()
        res = client.post(
            '/api/odk/translate-headers/',
            {
                'project_id': 99,
                'form_id': 'urdu_test_form',
                'headers': [{'key': 'q_name', 'text': 'آپ کا نام'}],
            },
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['suggestions']['q_name']['suggestion'], 'Respondent Full Name')

    def test_urdu_response_choices_translation_and_excel_override(self):
        FORM_QUESTIONNAIRE_CACHE['99_urdu_test_form'] = {
            'labels': {'city': 'شہر'},
            'choices': {
                'city': [
                    {'code': 1, 'label': 'لاہور'},
                    {'code': 2, 'label': 'اسلام آباد / راولپنڈی'},
                    {'code': 3, 'label': 'گوجرانوالہ'},
                    {'code': 4, 'label': 'ملتان'},
                    {'code': 5, 'label': 'فیصل آباد'},
                ]
            },
            'english_choices': {},
        }

        # 1. Translation endpoint suggests English for each Urdu city response
        client = APIClient()
        with patch('api.header_translation._translate_via_google', return_value=''), \
             patch('api.header_translation._translate_via_mymemory', return_value=''):
            res = client.post(
                '/api/odk/translate-headers/',
                {
                    'project_id': 99,
                    'form_id': 'urdu_test_form',
                    'headers': [
                        {'key': 'resp::city::1', 'text': 'لاہور', 'question_key': 'city', 'code': 1},
                        {'key': 'resp::city::2', 'text': 'اسلام آباد / راولپنڈی', 'question_key': 'city', 'code': 2},
                        {'key': 'resp::city::3', 'text': 'گوجرانوالہ', 'question_key': 'city', 'code': 3},
                        {'key': 'resp::city::4', 'text': 'ملتان', 'question_key': 'city', 'code': 4},
                        {'key': 'resp::city::5', 'text': 'فیصل آباد', 'question_key': 'city', 'code': 5},
                    ],
                },
                format='json',
            )
        self.assertEqual(res.status_code, 200)
        sugs = res.json()['suggestions']
        self.assertEqual(sugs['resp::city::1']['suggestion'], 'Lahore')
        self.assertEqual(sugs['resp::city::2']['suggestion'], 'Islamabad / Rawalpindi')
        self.assertEqual(sugs['resp::city::3']['suggestion'], 'Gujranwala')
        self.assertEqual(sugs['resp::city::4']['suggestion'], 'Multan')
        self.assertEqual(sugs['resp::city::5']['suggestion'], 'Faisalabad')

        # 2. Custom translated choices under group/city override Urdu survey_choices['city'] in Excel export
        payload = {
            'project_id': 99,
            'form_id': 'urdu_test_form',
            'selected_headers': [{'key': 'group/city', 'label': 'City'}],
            'custom_header_labels': {'group/city': 'City'},
            'custom_codebook': {
                'group/city': [
                    {'code': 1, 'label': 'Lahore'},
                    {'code': 2, 'label': 'Islamabad / Rawalpindi'},
                    {'code': 3, 'label': 'Gujranwala'},
                    {'code': 4, 'label': 'Multan'},
                    {'code': 5, 'label': 'Faisalabad'},
                ]
            },
            'rows': [
                {'group/city': 1},
                {'group/city': 2},
                {'group/city': 3},
                {'group/city': 4},
                {'group/city': 5},
            ],
            'banner_cuts': ['group/city'],
        }
        request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings'):
            response = export_odk_excel(request)

        self.assertEqual(response.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        ws_tab = wb['Tabulation']

        banner_sublabels = [cell.value for cell in ws_tab[2][5:] if cell.value]
        self.assertEqual(banner_sublabels, ['Lahore', 'Islamabad / Rawalpindi', 'Gujranwala', 'Multan', 'Faisalabad'])

        row_labels = [ws_tab.cell(r, 2).value for r in range(1, ws_tab.max_row + 1) if ws_tab.cell(r, 2).value]
        for eng_city in ('Lahore', 'Islamabad / Rawalpindi', 'Gujranwala', 'Multan', 'Faisalabad'):
            self.assertIn(eng_city, row_labels)
        self.assertNotIn('لاہور', row_labels)

    def test_preserve_banner_cut_order_respects_user_left_to_right_arrangement(self):
        base_payload = {
            'project_id': 99,
            'form_id': 'banner_order_test',
            'selected_headers': [
                {'key': 'gender', 'label': 'Gender'},
                {'key': 'city', 'label': 'City'},
                {'key': 'age', 'label': 'Age Group'},
            ],
            'rows': [
                {'gender': 'Male', 'city': 'Lahore', 'age': '18-24'},
                {'gender': 'Female', 'city': 'Karachi', 'age': '25-34'},
            ],
            'banner_cuts': ['age', 'city', 'gender'],
        }

        # With preserve_banner_cut_order=True, Sheet 2 follows the exact user arrangement.
        req_custom = APIRequestFactory().post(
            '/api/odk/export-excel/',
            {**base_payload, 'preserve_banner_cut_order': True},
            format='json',
        )
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings') as mock_save:
            res_custom = export_odk_excel(req_custom)

        self.assertEqual(res_custom.status_code, 200)
        wb_custom = openpyxl.load_workbook(io.BytesIO(res_custom.content))
        ws_custom = wb_custom['Tabulation']
        custom_titles = [cell.value for cell in ws_custom[1][5:] if cell.value]
        self.assertEqual(custom_titles, ['Age Group', 'City', 'Gender'])
        self.assertTrue(mock_save.call_args.args[2]['preserve_banner_cut_order'])

        # Without preserve_banner_cut_order, legacy default follows Database column order.
        req_default = APIRequestFactory().post(
            '/api/odk/export-excel/',
            base_payload,
            format='json',
        )
        with patch('api.odk_views.load_form_settings', return_value={}), \
             patch('api.odk_views._save_project_exported_file'), \
             patch('api.odk_views.save_form_settings'):
            res_default = export_odk_excel(req_default)

        self.assertEqual(res_default.status_code, 200)
        wb_default = openpyxl.load_workbook(io.BytesIO(res_default.content))
        ws_default = wb_default['Tabulation']
        default_titles = [cell.value for cell in ws_default[1][5:] if cell.value]
        self.assertEqual(default_titles, ['Gender', 'City', 'Age Group'])

    def test_translation_consistency_unicode_normalization_retry_and_batch_dedup(self):
        # 1. Arabic vs Urdu Unicode variants normalize reliably
        res_yeh = suggest_english_header('ماہانہ آمدني', key='income', allow_network=False)
        self.assertEqual(res_yeh['suggestion'], 'Monthly Income')
        self.assertEqual(res_yeh['source'], 'glossary')

        res_city = suggest_english_header('کراچي', key='city', allow_network=False)
        self.assertEqual(res_city['suggestion'], 'Karachi')

        # 2. Failed transient lookup must NOT poison _TRANSLATION_CACHE
        phrase = 'صارف کی مجموعی پسند اور ترجیح'
        _TRANSLATION_CACHE.clear()
        with patch('api.header_translation._translate_via_google', return_value=''), \
             patch('api.header_translation._translate_via_mymemory', return_value=''):
            failed = suggest_english_header(phrase, key='q_pref', allow_network=True)
        self.assertEqual(failed['suggestion'], '')

        with patch('api.header_translation._translate_via_google', return_value='Overall User Preference') as mock_g:
            retried = suggest_english_header(phrase, key='q_pref', allow_network=True)
        self.assertEqual(retried['suggestion'], 'Overall User Preference')
        self.assertEqual(mock_g.call_count, 1)

        # 3. Duplicate Urdu items in batch deduplicate and chunk cleanly via _translate_batch_google
        _TRANSLATION_CACHE.clear()
        items = [
            {'key': 'q1', 'text': 'مصنوعات کا منفرد ذائقہ کیسا رہا؟'},
            {'key': 'q2', 'text': 'مصنوعات کا منفرد ذائقہ کیسا رہا؟'},
            {'key': 'q3', 'text': 'پیکجنگ کا رنگ و انداز کیسا تھا؟'},
        ]
        with patch(
            'api.header_translation._translate_batch_google',
            return_value={
                'مصنوعات کا منفرد ذائقہ کیسا رہا؟': 'How was the unique product taste?',
                'پیکجنگ کا رنگ و انداز کیسا تھا؟': 'How was the packaging color and style?',
            },
        ) as mock_batch:
            batch_res = translate_headers_batch(items, allow_network=True)

        self.assertEqual(mock_batch.call_count, 1)
        self.assertEqual(len(mock_batch.call_args.args[0]), 2)
        self.assertEqual(batch_res[0]['suggestion'], 'How was the unique product taste?')
        self.assertEqual(batch_res[1]['suggestion'], 'How was the unique product taste?')
        self.assertEqual(batch_res[2]['suggestion'], 'How was the packaging color and style?')

    def test_force_batch_avoids_duplicate_requests_and_429_triggers_cooldown(self):
        _TRANSLATION_CACHE.clear()
        _PROVIDER_COOLDOWN_UNTIL.clear()

        # 1. force=True batch uses batch_resolved without calling _translate_via_google per item
        items = [
            {'key': 'q1', 'text': 'پہلا منفرد سوال کیا ہے؟'},
            {'key': 'q2', 'text': 'دوسرا منفرد سوال کیا ہے؟'},
        ]
        with patch(
            'api.header_translation._translate_batch_google',
            return_value={
                'پہلا منفرد سوال کیا ہے؟': 'What is the first unique question?',
                'دوسرا منفرد سوال کیا ہے؟': 'What is the second unique question?',
            },
        ), patch('api.header_translation._translate_via_google') as mock_single:
            res = translate_headers_batch(items, allow_network=True, force=True)

        self.assertEqual(mock_single.call_count, 0)
        self.assertEqual(res[0]['suggestion'], 'What is the first unique question?')
        self.assertEqual(res[1]['suggestion'], 'What is the second unique question?')

        # 2. HTTP 429 puts provider on cooldown so subsequent calls skip hitting it again
        class _Fake429Response:
            status_code = 429
            ok = False

        with patch('api.header_translation.requests.post', return_value=_Fake429Response()) as mock_post:
            first_out = _translate_via_clients5_batch(['ٹیسٹ جملہ'], sl='ur')
            second_out = _translate_via_clients5_batch(['دوسرا ٹیسٹ جملہ'], sl='ur')

        self.assertEqual(first_out, {})
        self.assertEqual(second_out, {})
        self.assertEqual(mock_post.call_count, 1)
        _PROVIDER_COOLDOWN_UNTIL.clear()


if __name__ == '__main__':
    unittest.main()
