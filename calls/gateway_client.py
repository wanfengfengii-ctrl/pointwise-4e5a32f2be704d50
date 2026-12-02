"""HTTP client used by the guide to claim permissions and read gateway facts.

The guide and the telephony gateway run as separate processes with separate
SQLite databases.  Every gateway interaction here is best-effort from the batch
state machine's point of view: a transport failure leaves the batch pending and
the next query/replay retries.
"""
from http.client import HTTPConnection, HTTPException
import json
import os
from urllib.parse import quote, urlsplit


class GatewayUnavailable(RuntimeError):
    pass


def gateway_base_url(server=None) -> str:
    url = getattr(server, 'gateway_url', None)
    if isinstance(url, str) and url.strip():
        return url.strip()
    for name in ('GATEWAY_URL', 'GUIDE_GATEWAY_URL', 'POINTWISE_GATEWAY_URL',
                'GATEWAY_BASE_URL', 'DEVICE_GATEWAY_URL'):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return 'http://127.0.0.1:8081'


def _encode_segment(value: str) -> str:
    return quote(str(value), safe='')


class GatewayClient:
    def __init__(self, base_url: str, timeout: float = 5.0):
        parsed = urlsplit(base_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError(f'invalid gateway base url: {base_url!r}')
        self.host = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        self.prefix = parsed.path.rstrip('/')
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None):
        payload = None if body is None else json.dumps(
            body, sort_keys=True, separators=(',', ':')).encode('utf-8')
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            headers = {'Content-Type': 'application/json'} if payload is not None else {}
            connection.request(method, self.prefix + path, payload, headers)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
        except (OSError, HTTPException) as error:
            raise GatewayUnavailable(f'gateway request failed: {error}') from error
        finally:
            connection.close()
        try:
            document = json.loads(raw.decode('utf-8')) if raw else {}
        except (ValueError, UnicodeDecodeError) as error:
            raise GatewayUnavailable('gateway returned a non-JSON response') from error
        if not isinstance(document, dict):
            raise GatewayUnavailable('gateway returned an unexpected document')
        return status, document

    def claim(self, call_id: str, request_id: str, actions: list[dict] | None = None):
        path = (f'/gateway/calls/{_encode_segment(call_id)}'
                f'/batches/{_encode_segment(request_id)}/claim')
        body = {} if actions is None else {'actions': actions}
        return self._request('POST', path, body)

    def get_call(self, call_id: str):
        path = f'/gateway/calls/{_encode_segment(call_id)}'
        return self._request('GET', path)
