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
from api.header_translation import contains_urdu, translate_headers_batch, translate_response_codebook
from api.odk_views import export_odk_excel


class ResponseTranslationTests(unittest.TestCase):
    def test_duplicate_unresolved_labels_share_one_fallback_attempt(self):
        items = [{'key': f'q{i}', 'text': 'ایک منفرد نامعلوم جواب'} for i in range(20)]
        with patch('api.header_translation._TRANSLATION_CACHE', {}), \
             patch('api.header_translation._translate_batch_google', return_value={}) as batch, \
             patch('api.header_translation._translate_via_google', return_value='') as google, \
             patch('api.header_translation._translate_via_mymemory', return_value='') as fallback:
            results = translate_headers_batch(items)
        self.assertEqual(batch.call_count, 1)
        self.assertEqual(google.call_count, 1)
        self.assertEqual(fallback.call_count, 1)
        self.assertEqual([result['key'] for result in results], [item['key'] for item in items])
        self.assertTrue(all(result['suggestion'] == '' for result in results))

    def test_questionnaire_english_beats_shared_machine_translation(self):
        items = [{'key': key, 'text': 'ایک منفرد نامعلوم جواب'} for key in ('q1', 'q2')]
        with patch('api.header_translation._TRANSLATION_CACHE', {}), \
             patch('api.header_translation._translate_batch_google', return_value={
                 items[0]['text']: 'Machine translation'
             }):
            results = translate_headers_batch(items, english_labels={'q1': 'Questionnaire wording'})
        self.assertEqual(results[0]['suggestion'], 'Questionnaire wording')
        self.assertEqual(results[1]['suggestion'], 'Machine translation')

    def test_s7_to_s11_options_translate_offline_with_layout_spacing(self):
        examples = {
            'پرائمر   ی سے کم': 'Below primary',
            'پانچویں سے آٹھویں   جماعت تک': 'Class 5 to 8',
            'میٹرک/ او لیول': 'Matric / O Level',
            'انٹرمیڈیٹ/ اے لیول': 'Intermediate / A Level',
            'گریجویٹ': 'Graduate',
            'پوسٹ گریجویٹ': 'Postgraduate',
            'غیر   ہنر مند مزدور': 'Unskilled worker',
            'پیٹی ٹریڈر (خوانچہ   فروش / ٹھیلے والا)': 'Petty trader (hawker / street vendor)',
            'ہنر   مند مزدور': 'Skilled worker',
            'نان ایگزیکٹو اسٹاف   (کلرک /سیلز مین)': 'Non-executive staff (clerk / salesperson)',
            'سپروائزر   لیول': 'Supervisor level',
            'افسر/ایگزیکٹو چھوٹے   دکاندار': 'Officer / executive / small shopkeeper',
            'لوئر /مڈل   افسر/ایگزیکٹو': 'Lower / middle officer / executive',
            'سیلف امپلا ئڈ/پیشہ   ورانہ خدمات دینے والے(ڈاکٹر/وکیل)': 'Self-employed / professional (doctor / lawyer)',
            'درمیانے درجے کے   کاروباری': 'Medium-sized business owner',
            'سینئر ایگزیکٹو/افسر': 'Senior executive / officer',
            'بڑے کاروباری/ فیکٹری   اونر': 'Large business / factory owner',
            'ریٹائرڈ': 'Retired',
            'گھریلو خاتون': 'Homemaker',
            'طالب علم': 'Student',
        }
        items = [{'key': str(i), 'text': text} for i, text in enumerate(examples)]
        with patch('api.header_translation._translate_batch_google') as network:
            results = translate_headers_batch(items)
        network.assert_not_called()
        for item, expected in zip(results, examples.values()):
            self.assertEqual(item['suggestion'], expected, item['text'])
            self.assertEqual(item['source'], 'glossary')

    def test_questionnaire_english_and_existing_edits_keep_codes_and_raw_values(self):
        codebook = {'s7': [
            {'code': '0.0', 'label': 'گریجویٹ', 'raw_value': 'original-zero'},
            {'code': 2, 'label': 'My English label', 'raw_value': 'original-two'},
            {'code': 7, 'label': 'پوسٹ گریجویٹ'},
        ]}
        original = copy.deepcopy(codebook)
        translated = translate_response_codebook(codebook, ['group/S7'],
                                                 english_choices={'s7': {'0': 'University graduate'}})
        self.assertEqual([ch['label'] for ch in translated['group/S7']],
                         ['University graduate', 'My English label', 'Postgraduate'])
        self.assertEqual([ch['code'] for ch in translated['group/S7']], ['0.0', 2, 7])
        self.assertEqual(translated['group/S7'][0]['raw_value'], 'original-zero')
        self.assertEqual(codebook, original)
        translated_dict = translate_response_codebook({'s7': {'7': 'پوسٹ گریجویٹ'}}, ['s7'])
        self.assertEqual(translated_dict['s7'], [{'code': '7', 'label': 'Postgraduate'}])

    def test_translation_failure_preserves_the_original_label(self):
        original = {'q': [{'code': 1, 'label': 'ایک منفرد نامعلوم جواب'}]}
        with patch('api.header_translation.translate_headers_batch', return_value=[
            {'key': 'resp::q::0', 'suggestion': ''}
        ]):
            self.assertEqual(translate_response_codebook(original, ['q']), original)

    def test_export_translates_all_choices_in_rows_and_banner_and_archives_labels(self):
        choices = [{'code': 1, 'label': 'گریجویٹ'}, {'code': 2, 'label': 'پوسٹ گریجویٹ'}]
        for enabled in (True, False):
            for survey_mode in (True, False):
                with self.subTest(enabled=enabled, survey_mode=survey_mode):
                    payload = {
                        'project_id': 99, 'form_id': 'response_translation_test',
                        'selected_headers': [{'key': 'group/S7', 'label': 'Education'}],
                        'custom_codebook': {'s7': choices},
                        'rows': [{'group/S7': 2}], 'banner_cuts': ['group/S7'],
                        'use_survey_choices': survey_mode, 'translate_response_labels': enabled,
                    }
                    request = APIRequestFactory().post('/api/odk/export-excel/', payload, format='json')
                    with patch('api.odk_views.FORM_QUESTIONNAIRE_CACHE', {}), \
                         patch('api.odk_views.load_form_settings', return_value={}), \
                         patch('api.odk_views.save_form_settings') as save, \
                         patch('api.odk_views._save_project_exported_file') as archive, \
                         patch('api.header_translation._translate_batch_google') as network, \
                         contextlib.redirect_stdout(io.StringIO()):
                        response = export_odk_excel(request)
                    self.assertEqual(response.status_code, 200)
                    network.assert_not_called()
                    wb = openpyxl.load_workbook(io.BytesIO(response.content))
                    ws = wb['Tabulation']
                    expected = ['Graduate', 'Postgraduate'] if enabled else [ch['label'] for ch in choices]
                    option_rows = [r for r in range(1, ws.max_row + 1) if ws.cell(r, 3).value is not None]
                    self.assertEqual([ws.cell(r, 2).value for r in option_rows], expected)
                    self.assertEqual([ws.cell(r, 3).value for r in option_rows], [1, 2])
                    self.assertEqual([ws.cell(r, 5).value for r in option_rows], [0, 1])
                    self.assertEqual(ws['F2'].value, expected[1])
                    self.assertEqual(wb['Database']['B2'].value, 2)
                    if enabled:
                        for definitions in (save.call_args.args[2]['custom_codebook']['group/S7'],
                                            archive.call_args.kwargs['payload']['custom_codebook']['group/S7']):
                            self.assertFalse(any(contains_urdu(ch['label']) for ch in definitions))


if __name__ == '__main__':
    unittest.main()
