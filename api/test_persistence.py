import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient
import openpyxl

from .models import ArchivedExport, FormData, FormPreference
from .odk_views import FORM_QUESTIONNAIRE_CACHE


class DatabasePersistenceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='one', password='test-password')
        self.other = get_user_model().objects.create_user(username='two', password='test-password')
        self.client = self.device(self.user)
        self.url = '/api/odk/projects/3/forms/form_a/'

    def device(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.get_or_create(user=user)[0].key}')
        return client

    def test_linkage_settings_restore_on_reopen_and_are_isolated_per_user_and_form(self):
        snapshot = {
            'project_id': 3, 'form_id': 'form_a', 'rows': [{'q1': '1', 'q2': '2'}],
            'selected_headers': ['q1', 'q2'],
            'custom_codebook': {'q1': [{'code': '1'}, {'code': '2'}], 'q2': [{'code': '1'}, {'code': '2'}]},
        }
        groups = [{
            'type': 'one-to-one', 'primary': ['q1'],
            'row_protection': {'operator': 'OR', 'conditions': [{'question': 'q2', 'values': ['2']}]},
            'comparisons': [{'id': 'rating', 'operator': 'OR', 'conditions': [
                {'primary': 'q1', 'old': ['1'], 'new': ['2']},
                {'primary': 'q1', 'old': ['2'], 'new': ['1']},
            ]}],
            'linked': {'q2': {'relationship': 'custom', 'rules': [
                {'comparison': 'rating', 'existing': '2', 'action': 'set', 'value': '1'},
            ]}},
        }]
        url = '/api/odk/exported-files/source/question-linkage/'
        with patch('api.odk_views._archive_query') as query:
            query.return_value.values_list.return_value.first.return_value = snapshot
            response = self.client.post(url, {'operation': 'save-settings', 'rows': snapshot['rows'], 'groups': groups}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            restored = self.device(self.user).post(url, {'operation': 'settings'}, format='json')
            self.assertEqual(restored.data['groups'], groups)
            other_user = self.device(self.other).post(url, {'operation': 'settings'}, format='json')
            self.assertEqual(other_user.data['groups'], [])
            snapshot['form_id'] = 'form_b'
            other_form = self.client.post(url, {'operation': 'settings'}, format='json')
            self.assertEqual(other_form.data['groups'], [])
            snapshot['form_id'] = 'form_a'
            invalid = [{**groups[0], 'primary': ['missing']}]
            response = self.client.post(url, {'operation': 'save-settings', 'rows': snapshot['rows'], 'groups': invalid}, format='json')
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.client.post(url, {'operation': 'settings'}, format='json').data['groups'], groups)
            self.assertEqual(self.client.post(url, {'operation': 'save-settings', 'rows': snapshot['rows'], 'groups': []}, format='json').status_code, 200)
            self.assertEqual(self.client.post(url, {'operation': 'settings'}, format='json').data['groups'], [])

    def test_login_creates_a_database_token_and_logout_revokes_it(self):
        client = APIClient()
        response = client.post('/api/auth/login/', {'username': 'one', 'password': 'test-password'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Token.objects.filter(key=response.data['token'], user=self.user).exists())
        client.credentials(HTTP_AUTHORIZATION=f'Token {response.data["token"]}')
        self.assertEqual(client.get('/api/auth/me/').data['user']['id'], self.user.id)
        self.assertEqual(client.post('/api/auth/logout/').status_code, 200)
        self.assertEqual(client.get('/api/auth/me/').status_code, 401)

    def test_headers_and_all_form_settings_restore_on_a_second_device(self):
        settings = {'selected_headers': ['group/q2', 'q1'], 'custom_codebook': {'q1': [{'code': '9', 'label': 'Custom'}]},
                    'banner_cuts': ['q1'], 'cut_ranges': {}, 'custom_header_labels': {'q1': 'Full question'},
                    'excel_styling': {'theme': 'navy'}, 'ordered_header_keys': ['q1'], 'question_metrics': {'q1': ['mean']}}
        response = self.client.post(self.url + 'save-settings/', settings, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.device(self.user).get(self.url + 'export-settings/').data['settings'], settings)
        self.assertEqual(FormPreference.objects.get(user=self.user).settings, settings)
        self.client.post(self.url + 'save-settings/', {'selected_headers': []}, format='json')
        restored = self.device(self.user).get(self.url + 'export-settings/').data['settings']
        self.assertEqual(restored['selected_headers'], [])
        self.assertEqual(restored['custom_codebook'], settings['custom_codebook'])

    def test_preferences_are_isolated_per_user_project_and_form_and_require_auth(self):
        self.client.post(self.url + 'save-settings/', {'selected_headers': ['q1']}, format='json')
        self.assertNotIn('selected_headers', self.device(self.other).get(self.url + 'export-settings/').data['settings'])
        self.assertNotIn('selected_headers', self.client.get('/api/odk/projects/4/forms/form_a/export-settings/').data['settings'])
        self.assertNotIn('selected_headers', self.client.get('/api/odk/projects/3/forms/form_b/export-settings/').data['settings'])
        self.assertEqual(APIClient().post(self.url + 'save-settings/', {'selected_headers': []}, format='json').status_code, 401)
        self.assertEqual(self.client.post(self.url + 'save-settings/', {'selected_headers': 'q1'}, format='json').status_code, 400)
        self.assertEqual(FormPreference.objects.get(user=self.user).settings['selected_headers'], ['q1'])

    def test_upload_and_questionnaire_survive_memory_cache_reset(self):
        response = self.client.post('/api/odk/parse-outsource-file/', {
            'project_id': 3, 'form_id': 'form_a', 'file': SimpleUploadedFile('external.csv', b'Id,Region\n1,North\n')})
        self.assertEqual(response.status_code, 200)
        stored = FormData.objects.get(project_id=3, form_id='form_a')
        self.assertEqual(bytes(stored.source_file), b'Id,Region\n1,North\n')
        self.assertEqual(self.device(self.user).get(self.url + 'export-settings/').data['outsource_file_data']['rows'][0]['Region'], 'North')
        wb = openpyxl.Workbook()
        survey = wb.active
        survey.title = 'survey'
        survey.append(['type', 'name', 'label'])
        survey.append(['select_one answers', 'q1', 'Full question'])
        choices = wb.create_sheet('choices')
        choices.append(['list_name', 'name', 'label'])
        choices.append(['answers', '1', 'Yes'])
        content = io.BytesIO()
        wb.save(content)
        response = self.client.post(self.url + 'upload-questionnaire/', {'file': SimpleUploadedFile('form.xlsx', content.getvalue())})
        self.assertEqual(response.status_code, 200)
        FORM_QUESTIONNAIRE_CACHE.clear()
        with patch('api.odk_views.requests.get', side_effect=AssertionError('Should read questionnaire from DB')):
            restored = self.device(self.user).get(self.url + 'survey-choices/')
        self.assertTrue(restored.data['has_choices'])
        self.assertEqual(restored.data['labels']['q1'], 'Full question')

    def test_theme_is_saved_in_database_per_account(self):
        self.assertEqual(self.client.patch('/api/auth/preferences/', {'theme': 'dark'}, format='json').status_code, 200)
        self.assertEqual(self.device(self.user).get('/api/auth/preferences/').data['settings']['theme'], 'dark')
        self.client.patch('/api/auth/preferences/', {'sidebar_collapsed': True}, format='json')
        appearance = self.device(self.user).get('/api/auth/preferences/').data['settings']
        self.assertEqual(appearance, {'theme': 'dark', 'sidebar_collapsed': True})
        self.assertNotIn('theme', self.device(self.other).get('/api/auth/preferences/').data['settings'])
        self.assertEqual(self.client.patch('/api/auth/preferences/', {'theme': 'other'}, format='json').status_code, 400)

    def test_all_dashboard_palettes_restore_on_another_device_in_both_modes(self):
        for theme in ('light', 'dark', 'ocean', 'ocean-dark', 'forest', 'forest-dark', 'plum', 'plum-dark'):
            with self.subTest(theme=theme):
                response = self.client.patch('/api/auth/preferences/', {'theme': theme}, format='json')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.device(self.user).get('/api/auth/preferences/').data['settings']['theme'], theme)
        self.assertNotIn('theme', self.device(self.other).get('/api/auth/preferences/').data['settings'])
        self.assertEqual(self.client.patch('/api/auth/preferences/', {'theme': 'plum-light'}, format='json').status_code, 400)
        self.assertEqual(self.client.get('/api/auth/preferences/').data['settings']['theme'], 'plum-dark')

    def test_legacy_import_is_non_destructive_and_database_serves_archive_without_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            form = root / 'proj_8' / 'old_form'
            form.mkdir(parents=True)
            (form / 'export_settings.json').write_text(json.dumps({'custom_header_labels': {'q1': 'Imported'}}))
            archive = root / 'proj_8' / 'exports'
            archive.mkdir()
            summary = {'file_id': 'legacy_1', 'form_id': 'old_form', 'filename': 'original.xlsx', 'created_at': timezone.now().isoformat()}
            (archive / 'exports_manifest.json').write_text(json.dumps([summary]))
            (archive / 'legacy_1.xlsx').write_bytes(b'original workbook')
            (archive / 'snapshot_legacy_1.json').write_text(json.dumps({'selected_headers': [{'key': 'q1', 'label': 'Imported'}], 'rows': [{'q1': '1'}]}))
            call_command('import_workspace_storage', source=str(root), stdout=io.StringIO())
            self.assertTrue((archive / 'legacy_1.xlsx').exists())
            (archive / 'legacy_1.xlsx').unlink()
            restored = self.client.get('/api/odk/exported-files/legacy_1/download/?project_id=8')
            self.assertEqual(restored.content, b'original workbook')
            self.assertEqual(self.client.get('/api/odk/projects/8/forms/old_form/export-settings/').data['settings']['custom_header_labels']['q1'], 'Imported')
            ArchivedExport.objects.get(pk='legacy_1').delete()
            call_command('import_workspace_storage', source=str(root), stdout=io.StringIO())
            self.assertFalse(ArchivedExport.objects.filter(pk='legacy_1').exists())

    def test_archive_pages_load_only_metadata_and_header_pages_do_not_fetch_rows(self):
        for index in range(7):
            ArchivedExport.objects.create(file_id=f'exp_{index}', project_id=3, form_id='form_a', created_at=timezone.now(),
                summary={'filename': f'Workbook {index}.xlsx', 'form_name': 'Study'}, snapshot={'rows': [{'q1': '1'}]},
                headers=[{'key': f'q{i}', 'label': f'Question {i}'} for i in range(45)], content=b'workbook')
        from django.test.utils import CaptureQueriesContext
        from django.db import connection
        with CaptureQueriesContext(connection) as queries:
            first = self.client.get('/api/odk/projects/3/exported-files/')
        self.assertEqual(len(first.data['files']), 5)
        self.assertEqual(len(self.client.get('/api/odk/projects/3/exported-files/?page=2').data['files']), 2)
        self.assertFalse(any('"snapshot"' in q['sql'] or '"content"' in q['sql'] for q in queries))
        with CaptureQueriesContext(connection) as queries:
            headers = self.client.get('/api/odk/exported-files/exp_0/detail/?project_id=3&headers_page=2')
        self.assertEqual(len(headers.data['headers']), 20)
        self.assertEqual(headers.data['headers'][0]['key'], 'q20')
        self.assertFalse(any('"snapshot"' in q['sql'] or '"content"' in q['sql'] for q in queries))

    def test_export_stores_workbook_and_cleaned_snapshot_in_database(self):
        groups = [{'label': 'Combined', 'members': [{'key': 'q1', 'label': 'Selected', 'code': 9, 'value': 1}],
                   'outputs': [{'name': 'Combined', 'format': 'codes'}, {'name': 'Words', 'format': 'labels'}], 'keep_sources': True}]
        self.client.post(self.url + 'save-settings/', {'selected_headers': ['q1']}, format='json')
        with contextlib.redirect_stdout(io.StringIO()):
            response = self.client.post('/api/odk/export-excel/', {
                'project_id': 3, 'form_id': 'form_a', 'selected_headers': [{'key': 'q1', 'label': 'Question'}],
                'rows': [{'q1': '1'}, {'q1': '2'}], 'banner_cuts': [],
                'database_groups': groups,
            }, format='json')
        self.assertEqual(response.status_code, 200)
        file_id = response['X-Export-File-Id']
        record = ArchivedExport.objects.get(pk=file_id)
        self.assertEqual(bytes(record.content), response.content)
        self.assertEqual(record.snapshot['rows'], [{'q1': '1'}, {'q1': '2'}])
        self.assertEqual(record.snapshot['database_groups'], groups)
        self.assertEqual(FormPreference.objects.get(user=self.user).settings['database_groups'], groups)
        sheet = openpyxl.load_workbook(io.BytesIO(response.content))['Database']
        self.assertEqual([cell.value for cell in sheet[1]], ['SR#', 'Combined', 'Words', 'Question'])
        self.assertEqual(sheet['B2'].value, 9)
        self.assertEqual(FormPreference.objects.get(user=self.user).settings['selected_headers'], ['q1'])
        with contextlib.redirect_stdout(io.StringIO()):
            cleaned = self.client.post(f'/api/odk/exported-files/{file_id}/save-cleaned/', {'project_id': 3, 'rows': [{'q1': '2'}]}, format='json')
        self.assertEqual(cleaned.status_code, 200)
        self.assertTrue(ArchivedExport.objects.get(pk=cleaned['X-Export-File-Id']).summary['is_cleaned'])
        self.assertEqual(ArchivedExport.objects.get(pk=cleaned['X-Export-File-Id']).snapshot['database_groups'], groups)
        cleaned_sheet = openpyxl.load_workbook(io.BytesIO(cleaned.content))['Database']
        self.assertIsNone(cleaned_sheet['B2'].value)
        self.assertEqual(cleaned_sheet['D2'].value, 2)
