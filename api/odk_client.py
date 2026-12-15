"""Live ODK requests with explicit errors and slow-server tolerance."""
import os
import threading
import time

import requests
from rest_framework.exceptions import APIException


READ_TIMEOUT = float(os.environ.get('ODK_READ_TIMEOUT', '60'))
TIMEOUT = (10, READ_TIMEOUT)
_session_lock = threading.Lock()
_auth_lock = threading.Lock()
_session_cache = {}


class OdkError(APIException):
    status_code = 502

    def __init__(self, message, code='odk_error', status_code=502):
        self.status_code = status_code
        super().__init__({'error': message, 'code': code, 'source': 'live_odk'})


def request_response(method, url, *, operation, timeout=TIMEOUT, **kwargs):
    try:
        response = getattr(requests, method)(url, timeout=timeout, **kwargs)
    except requests.Timeout:
        raise OdkError(
            f'ODK Central timed out while {operation}. The server may be slow; '
            f'the read timeout is {READ_TIMEOUT:g} seconds. Please retry.',
            'odk_timeout', 504,
        ) from None
    except requests.ConnectionError:
        raise OdkError(
            f'Cannot connect to ODK Central while {operation}. Check the server address, network, VPN, and TLS certificate.',
            'odk_connection_error', 503,
        ) from None
    except requests.RequestException:
        raise OdkError(f'ODK Central request failed while {operation}. Please retry.') from None

    if response.status_code in (401, 403):
        with _session_lock:
            _session_cache.clear()
        reason = ('The configured credentials or session were rejected.' if response.status_code == 401
                  else 'The configured ODK account does not have permission to access this data.')
        raise OdkError(f'ODK Central returned HTTP {response.status_code} while {operation}. {reason}', 'odk_access_denied')
    if not response.ok:
        error = OdkError(f'ODK Central returned HTTP {response.status_code} while {operation}.', 'odk_http_error')
        error.upstream_status = response.status_code
        raise error
    return response


def request_json(method, url, *, operation, timeout=TIMEOUT, **kwargs):
    response = request_response(method, url, operation=operation, timeout=timeout, **kwargs)
    try:
        return response.json()
    except ValueError:
        raise OdkError(f'ODK Central returned an invalid JSON response while {operation}.', 'odk_invalid_response') from None


def get_session(base_url, email, password):
    missing = [key for key, value in [('ODK_BASE_URL', base_url), ('ODK_EMAIL', email), ('ODK_PASSWORD', password)] if not value]
    if missing:
        raise OdkError('ODK Central is not configured. Set ' + ', '.join(missing) + ' in BE/.env.', 'odk_not_configured', 503)
    with _auth_lock:
        cache_key = (base_url, email, password)
        with _session_lock:
            cached = _session_cache.get(cache_key)
            if cached and cached[1] > time.monotonic():
                return cached[0], None
        data = request_json('post', f'{base_url}/v1/sessions', operation='signing in', json={'email': email, 'password': password})
        token = data.get('token') if isinstance(data, dict) else None
        if not token:
            raise OdkError('ODK Central sign-in returned no session token.', 'odk_invalid_response')
        with _session_lock:
            _session_cache[cache_key] = (token, time.monotonic() + 1800)
        return token, None


def get_collection(url, token, *, operation, timeout=TIMEOUT, extended_metadata=False):
    headers = {'Authorization': f'Bearer {token}'}
    if extended_metadata:
        headers['X-Extended-Metadata'] = 'true'
    data = request_json('get', url, operation=operation, timeout=timeout, headers=headers)
    if not isinstance(data, list):
        raise OdkError(f'ODK Central returned an invalid list while {operation}.', 'odk_invalid_response')
    return data
