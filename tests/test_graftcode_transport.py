"""Client contract checks using a loopback test server, not vendor runtime proof."""
import hashlib
import json
import secrets
import threading
from contextlib import contextmanager
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest

from tfmutate.graftcode_client import GraftcodeClient, GraftcodeError, read_token

METHODS = {
    'oasis_start': {'token', 'request_id', 'preset'},
    'oasis_status': {'token', 'job_id'},
    'oasis_cancel': {'token', 'job_id'},
    'oasis_result': {'token', 'job_id'},
}


@contextmanager
def contract_server(*, changed_registry=False, bad_digest=False, redirect_to=None, vendor_shape=False):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, status, body=None, **headers):
            self.send_response(status)
            for name, val in headers.items():
                self.send_header(name, val)
            if body is not None:
                self.send_header('Content-Type', 'application/json')
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, message, self.headers.get('Mcp-Session-Id')))
            if redirect_to:
                self._send(307, Location=redirect_to)
                return
            assert self.path == '/mcp'
            method = message['method']
            headers = {}
            result: dict
            if method == 'initialize':
                result = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fixture', 'version': '1'}}
                headers = {'Mcp-Session-Id': 'contract-test-session'}
            elif method == 'notifications/initialized':
                self._send(202)
                return
            elif method == 'tools/list':
                wire_type = ['string', 'integer', 'number'] if vendor_shape else 'string'
                result = {'tools': [{'name': name if vendor_shape else f'oasis_receiver.OasisWorker.{name}',
                                     'inputSchema': {'type': 'object', 'properties': {a: {'type': wire_type} for a in fields},
                                                     'required': sorted(fields)}}
                                    for name, fields in METHODS.items() if not (changed_registry and name == 'oasis_cancel')]}
            else:
                assert method == 'tools/call'
                suffix = message['params']['name'].rsplit('.', 1)[-1]
                args = message['params']['arguments']
                assert set(args) == METHODS[suffix]
                job = {'state': 'running', 'job_id': '5' * 32}
                if suffix == 'oasis_result':
                    csv_text = 'id,state\nexample,completed\n'
                    job = {'state': 'completed', 'job_id': '5' * 32, 'csv': csv_text,
                           'csv_sha256': hashlib.sha256(csv_text.encode()).hexdigest() if not bad_digest else '0' * 64}
                payload = {'protocol': 'oasis-worker-v1', 'ok': True, 'job': job}
                result = {'content': [{'type': 'text', 'text': json.dumps(payload)}]}
                if vendor_shape:
                    result['structuredContent'] = {'value': json.dumps(payload)}
                    result['content'] = [{'type': 'text', 'text': json.dumps(result['structuredContent'])}]
            self._send(200, {'jsonrpc': '2.0', 'id': message['id'], 'result': result}, **headers)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/mcp', calls
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_client_uses_discovery_and_session_then_verifies_result_digest():
    token = secrets.token_hex(32)
    with contract_server() as (url, calls):
        client = GraftcodeClient(url, token)
        job = client.start('1' * 32, 'baseline')
        assert client.result(job['job_id'])['state'] == 'completed'
    assert [msg['method'] for _, msg, _ in calls] == ['initialize', 'notifications/initialized', 'tools/list', 'tools/call', 'tools/call']
    assert all(session == 'contract-test-session' for _, _, session in calls[1:])


def test_client_accepts_gateway_152_string_union_and_value_envelope():
    # The Linux v1.5.2 tools/list response advertised this primitive union.
    with contract_server(vendor_shape=True) as (url, calls):
        client = GraftcodeClient(url, secrets.token_hex(32))
        assert client.status('5' * 32)['state'] == 'running'
    assert calls[-1][1]['params']['name'] == 'oasis_status'


def test_incomplete_gateway_response_has_stable_error_and_safe_close(monkeypatch):
    client = GraftcodeClient('http://127.0.0.1:1/mcp', secrets.token_hex(32))
    reply = MagicMock()
    response = reply.__enter__.return_value
    response.headers.get.return_value = 'test-session'
    response.headers.get_content_type.return_value = 'application/json'
    response.status = 200
    response.read.side_effect = IncompleteRead(b'{')
    monkeypatch.setattr(client._opener, 'open', lambda *args, **kwargs: reply)
    with pytest.raises(GraftcodeError, match='^gateway_unavailable$'):
        client.connect()
    client.close()
    assert client._session is None
    assert response.read.call_count == 2


def test_client_refuses_changed_contract_and_modified_artifact():
    with contract_server(changed_registry=True) as (url, _):
        with pytest.raises(GraftcodeError, match='contract_mismatch'):
            GraftcodeClient(url, secrets.token_hex(32)).status('1' * 32)
    with contract_server(bad_digest=True) as (url, _):
        with pytest.raises(GraftcodeError, match='artifact_integrity'):
            GraftcodeClient(url, secrets.token_hex(32)).result('5' * 32)


def test_client_never_follows_redirects_or_sends_to_plain_http_remote():
    with pytest.raises(ValueError, match='HTTPS'):
        GraftcodeClient('http://example.com/mcp', secrets.token_hex(32))
    with contract_server() as (target, target_calls):
        with contract_server(redirect_to=target) as (url, _):
            with pytest.raises(GraftcodeError, match='gateway_http_307'):
                GraftcodeClient(url, secrets.token_hex(32)).status('1' * 32)
    assert not target_calls


def test_token_file_must_be_private_regular_and_not_a_symlink(tmp_path):
    path = tmp_path / 'token'
    token = secrets.token_hex(32)
    path.write_text(token + '\n', encoding='ascii')
    path.chmod(0o644)
    with pytest.raises(ValueError):
        read_token(path)
    path.chmod(0o600)
    assert read_token(path) == token
    alias = tmp_path / 'alias'
    alias.symlink_to(path)
    with pytest.raises((ValueError, OSError)):
        read_token(alias)


def test_token_file_requires_exact_token_with_optional_single_newline(tmp_path):
    token = secrets.token_hex(32)
    path = tmp_path / 'token'
    path.touch(mode=0o600)
    path.write_bytes(token.encode())
    assert read_token(path) == token
    path.write_bytes(token.encode() + b'\n')
    assert read_token(path) == token
    for extra in (b'\n\n', b'\n\n\nextra', b'\r\n', b' '):
        path.write_bytes(token.encode() + extra)
        with pytest.raises(ValueError, match='invalid token file'):
            read_token(path)
