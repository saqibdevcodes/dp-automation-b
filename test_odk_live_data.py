import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()

import requests
from rest_framework.test import APIRequestFactory
from api import odk_client, odk_views


def response(data, status=200):
    return Mock(ok=200 <= status < 300, status_code=status, json=Mock(return_value=data))


class LiveDataTests(unittest.TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        odk_views.FORM_SUBMISSIONS_CACHE.clear()
        odk_client._session_cache.clear()
        self.session = patch.object(odk_views, 'get_odk_session', return_value=('token', None))
        self.session.start()
        self.addCleanup(self.session.stop)

    def call(self, view, *args):
        return view(self.factory.get('/'), *args)

    def test_empty_projects_stay_empty(self):
        with patch('requests.get', return_value=response([])):
            result = self.call(odk_views.get_odk_projects)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['projects'], [])
        self.assertEqual(result.data['source'], 'live_odk')

    def test_empty_forms_stay_empty_for_any_project(self):
        with patch('requests.get', return_value=response([])):
            result = self.call(odk_views.get_odk_forms, 123)
        self.assertEqual(result.data['forms'], [])
        self.assertEqual(result.data['total'], 0)

    def test_live_projects_are_returned(self):
        projects = [{'id': 777, 'name': 'Real project'}]
        with patch('requests.get', return_value=response(projects)):
            result = self.call(odk_views.get_odk_projects)
        self.assertEqual(result.data['projects'], projects)

    def test_timeouts_are_visible_on_projects_and_forms(self):
        for view, args in [(odk_views.get_odk_projects, ()), (odk_views.get_odk_forms, (123,))]:
            with self.subTest(view=view.__name__), patch('requests.get', side_effect=requests.ReadTimeout()):
                result = self.call(view, *args)
                self.assertEqual(result.status_code, 504)
                self.assertEqual(result.data['code'], 'odk_timeout')
                self.assertIn('timed out', result.data['error'])

    def test_access_and_server_errors_are_visible(self):
        for code in [401, 403, 404, 500]:
            with self.subTest(code=code), patch('requests.get', return_value=response({}, code)):
                result = self.call(odk_views.get_odk_projects)
                self.assertEqual(result.status_code, 502)
                self.assertIn(str(code), result.data['error'])
                self.assertNotIn('projects', result.data)

    def test_connection_failure_is_visible(self):
        with patch('requests.get', side_effect=requests.ConnectionError()):
            result = self.call(odk_views.get_odk_projects)
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.data['code'], 'odk_connection_error')

    def test_malformed_json_is_visible(self):
        invalid = response(None)
        invalid.json.side_effect = ValueError()
        with patch('requests.get', return_value=invalid):
            result = self.call(odk_views.get_odk_projects)
        self.assertEqual(result.data['code'], 'odk_invalid_response')

    def test_empty_submissions_stay_empty(self):
        with patch('requests.get', return_value=response({'value': [], '@odata.count': 0})), \
             patch.object(odk_views, 'get_form_questionnaire_labels', return_value={}):
            result = self.call(odk_views.get_odk_submissions, 123, 'real_form')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['rows'], [])
        self.assertEqual(result.data['source'], 'live_odk')

    def test_submissions_timeout_is_not_cached_as_empty(self):
        with patch('requests.get', side_effect=requests.ReadTimeout()):
            result = self.call(odk_views.get_odk_submissions, 123, 'real_form')
        self.assertEqual(result.status_code, 504)
        self.assertEqual(odk_views.FORM_SUBMISSIONS_CACHE, {})

    def test_invalid_form_is_rejected(self):
        result = self.call(odk_views.get_odk_submissions, 123, 'undefined')
        self.assertEqual(result.status_code, 400)

    def test_empty_entity_lists_stay_empty(self):
        with patch('requests.get', return_value=response([])):
            result = self.call(odk_views.get_form_entity_lists, 123, 'real_form')
        self.assertEqual(result.data['entity_lists'], [])

    def test_empty_entity_export_stays_empty(self):
        csv = response(None)
        csv.text = 'name,label\n'
        with patch('requests.get', return_value=csv):
            result = self.call(odk_views.get_entity_list_data, 123, 'real_form', 'people')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['rows'], [])

    def test_entity_timeout_is_visible(self):
        with patch('requests.get', side_effect=requests.ReadTimeout()):
            result = self.call(odk_views.get_entity_list_data, 123, 'real_form', 'people')
        self.assertEqual(result.status_code, 504)

    def test_distinct_values_timeout_is_visible(self):
        with patch('requests.get', side_effect=requests.ReadTimeout()):
            result = self.call(odk_views.get_header_distinct_values, 123, 'real_form')
        self.assertEqual(result.status_code, 504)

    def test_failed_later_page_does_not_return_partial_data(self):
        with patch('requests.get', side_effect=[response({'value': [{'id': 1}], '@odata.count': 2}), requests.ReadTimeout()]):
            with self.assertRaises(odk_client.OdkError):
                odk_views.fetch_odata_collection_chunked('https://odk.test/records', 'token', batch_size=1)

    def test_session_is_reused_and_has_longer_timeout(self):
        with patch('requests.post', return_value=response({'token': 'real-token'})) as post:
            first = odk_client.get_session('https://odk.test', 'email', 'secret')
            second = odk_client.get_session('https://odk.test', 'email', 'secret')
        self.assertEqual(first, second)
        self.assertEqual(post.call_count, 1)
        self.assertGreaterEqual(post.call_args.kwargs['timeout'][1], 60)

    def test_missing_configuration_is_explicit(self):
        with self.assertRaises(odk_client.OdkError) as caught:
            odk_client.get_session('', '', '')
        self.assertEqual(caught.exception.status_code, 503)
        self.assertIn('ODK_BASE_URL', str(caught.exception.detail))


if __name__ == '__main__':
    unittest.main()
