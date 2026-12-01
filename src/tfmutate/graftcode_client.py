"""Opt-in synchronous client for a private Graftcode Gateway. No local fallback."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib import error, parse, request

PROTOCOL = 'oasis-worker-v1'
MCP_VERSION = '2025-06-18'
SUPPORTED_MCP = {MCP_VERSION, '2025-03-26', '2025-11-25'}
TOKEN = re.compile(r'[a-f0-9]{64}\Z')
ID = re.compile(r'[a-f0-9]{32}\Z')
ERROR_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
TOOL_NAME = re.compile(r'[a-zA-Z0-9_.:/-]{1,200}\Z')
PRESETS = ('baseline', 'strengthened')
PROFILE = re.compile(r'repo-[a-z0-9][a-z0-9-]{0,43}\Z')
HOSTED_ENV = ('OASIS_REMOTE_TEAM_ID', 'OASIS_REMOTE_PROFILE_FILE', 'OASIS_REMOTE_BUNDLE_DIR')
TOOLS = {
    'oasis_start': {'token', 'request_id', 'preset'},
    'oasis_status': {'token', 'job_id'},
    'oasis_cancel': {'token', 'job_id'},
    'oasis_result': {'token', 'job_id'},
}
MAX_RESPONSE = 512 * 1024
MAX_WORKER_PAYLOAD = 128 * 1024


def valid_preset(value: object) -> bool:
    return isinstance(value, str) and (value in PRESETS or PROFILE.fullmatch(value) is not None)


class GraftcodeError(RuntimeError):
    """A safe, stable transport or worker error; never includes remote exception text."""


def read_token(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or (hasattr(os, 'geteuid') and info.st_uid != os.geteuid())):
            raise ValueError('token file must be a private regular file owned by this user')
        try:
            token = source.read(66).removesuffix(b'\n').decode('ascii')
        except UnicodeError as exc:
            raise ValueError('invalid token file') from exc
    if not TOKEN.fullmatch(token):
        raise ValueError('invalid token file')
    return token


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_endpoint(url: str) -> str:
    p = parse.urlsplit(url)
    if (p.scheme not in {'http', 'https'} or not p.hostname or p.username is not None
            or p.password is not None or p.query or p.fragment or p.path != '/mcp'):
        raise ValueError('Gateway must be an HTTPS /mcp URL without credentials or query parameters')
    if p.scheme == 'http' and p.hostname not in {'127.0.0.1', '::1'}:
        raise ValueError('HTTPS is required outside literal loopback')
    if p.port == 0:
        raise ValueError('invalid Gateway port')
    return url


def _decode_stream(response, deadline: float) -> bytes:
    """Consume one bounded SSE data event, not an unbounded subscription."""
    used = 0
    data = []
    while time.monotonic() < deadline:
        line = response.readline(MAX_RESPONSE - used + 1)
        used += len(line)
        if used > MAX_RESPONSE:
            raise GraftcodeError('gateway_response_too_large')
        if not line or line in {b'\n', b'\r\n'}:
            if data:
                return b'\n'.join(data)
            if not line:
                break
        elif line.startswith(b'data:'):
            data.append(line[5:].strip())
    raise GraftcodeError('invalid_gateway_stream')


def _accepts_string(prop: object) -> bool:
    wire = prop.get('type') if isinstance(prop, dict) else None
    # Gateway 1.5.2 uses this union for Python str. The client/receiver
    # still accept only strings for Oasis parameters.
    return wire == 'string' or (isinstance(wire, list) and len(wire) == 3
                                and all(isinstance(t, str) for t in wire)
                                and set(wire) == {'string', 'integer', 'number'})


def _unpack_payload(value: object) -> dict | None:
    for _ in range(4):
        if isinstance(value, dict) and value.get('protocol') == PROTOCOL:
            return value
        if isinstance(value, dict) and value.keys() == {'value'}:
            value = value['value']
        elif isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                break
        else:
            break
    return None


class GraftcodeClient:
    def __init__(self, endpoint: str, token: str, *, timeout: float = 10):
        self.endpoint = _validate_endpoint(endpoint)
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ValueError('invalid worker token')
        if not 0 < timeout <= 30:
            raise ValueError('timeout must be in (0, 30] seconds')
        self._token = token
        self._timeout = timeout
        self._request_id = 0
        self._session = None
        self._version = None
        self._tools: dict[str, str] = {}
        self._opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def _send(self, method: str, body: dict | None = None) -> dict | None:
        headers = {'Accept': 'application/json, text/event-stream'}
        if self._version:
            headers['MCP-Protocol-Version'] = self._version
        if self._session:
            headers['Mcp-Session-Id'] = self._session
        wire = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            wire = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()
        req = request.Request(self.endpoint, data=wire, headers=headers, method=method)
        deadline = time.monotonic() + self._timeout
        try:
            with self._opener.open(req, timeout=self._timeout) as response:
                session = response.headers.get('Mcp-Session-Id')
                if session:
                    if (len(session) > 256 or any(not 33 <= ord(c) <= 126 for c in session)
                            or (self._session and session != self._session)):
                        raise GraftcodeError('invalid_gateway_session')
                    self._session = session
                if response.status in {202, 204} and (not body or 'id' not in body):
                    return None
                if response.headers.get_content_type() == 'text/event-stream':
                    raw = _decode_stream(response, deadline)
                elif response.headers.get_content_type() == 'application/json':
                    raw = response.read(MAX_RESPONSE + 1)
                else:
                    raise GraftcodeError('invalid_gateway_content_type')
        except error.HTTPError as exc:
            exc.close()
            raise GraftcodeError(f'gateway_http_{exc.code}') from None
        except (OSError, HTTPException):
            raise GraftcodeError('gateway_unavailable') from None
        if len(raw) > MAX_RESPONSE:
            raise GraftcodeError('gateway_response_too_large')
        try:
            value = json.loads(raw)
        except (UnicodeError, ValueError, RecursionError):
            raise GraftcodeError('invalid_gateway_json') from None
        if not isinstance(value, dict):
            raise GraftcodeError('invalid_gateway_json')
        return value

    def _rpc(self, method: str, params: dict) -> dict:
        self._request_id += 1
        result = self._send('POST', {'jsonrpc': '2.0', 'id': self._request_id, 'method': method, 'params': params})
        if not result or result.get('jsonrpc') != '2.0' or type(result.get('id')) is not int or result['id'] != self._request_id:
            raise GraftcodeError('invalid_gateway_response')
        if 'error' in result or not isinstance(result.get('result'), dict):
            raise GraftcodeError('gateway_rpc_error')
        return result['result']

    def connect(self) -> None:
        if self._tools:
            return
        info = self._rpc('initialize', {'protocolVersion': MCP_VERSION,
                                       'capabilities': {}, 'clientInfo': {'name': 'oasis-worker-client', 'version': '1'}})
        version = info.get('protocolVersion')
        if not isinstance(version, str) or version not in SUPPORTED_MCP:
            raise GraftcodeError('incompatible_gateway_protocol')
        self._version = version
        self._send('POST', {'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        registry = self._rpc('tools/list', {})
        discovered = registry.get('tools')
        if not isinstance(discovered, list) or len(discovered) != len(TOOLS) or registry.get('nextCursor'):
            raise GraftcodeError('contract_mismatch')
        tools = {}
        for tool in discovered:
            name = tool.get('name') if isinstance(tool, dict) else None
            if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
                raise GraftcodeError('contract_mismatch')
            # Gateway may qualify a static method with its module or class.
            names = [key for key in TOOLS if name == key or any(name.endswith(sep + key) for sep in '._:/-')]
            schema = tool.get('inputSchema')
            if not isinstance(schema, dict) or schema.get('type') != 'object':
                raise GraftcodeError('contract_mismatch')
            properties, required = schema.get('properties'), schema.get('required')
            if (len(names) != 1 or names[0] in tools or not isinstance(properties, dict)
                    or set(properties) != TOOLS[names[0]]
                    or (required is not None and (not isinstance(required, list)
                        or not all(isinstance(k, str) for k in required) or set(required) != TOOLS[names[0]]))
                    or not all(_accepts_string(p) for p in properties.values())):
                raise GraftcodeError('contract_mismatch')
            tools[names[0]] = name
        self._tools = tools

    def _call(self, name: str, **params: str) -> dict:
        self.connect()
        result = self._rpc('tools/call', {'name': self._tools[name], 'arguments': {'token': self._token, **params}})
        if result.get('isError'):
            raise GraftcodeError('gateway_tool_error')
        payload = _unpack_payload(result.get('structuredContent'))
        if payload is None:
            content = result.get('content')
            if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
                raise GraftcodeError('invalid_worker_response')
            item = content[0]
            if item.get('type') != 'text' or not isinstance(item.get('text'), str):
                raise GraftcodeError('invalid_worker_response')
            payload = _unpack_payload(item['text'])
        if payload is None:
            raise GraftcodeError('invalid_worker_response')
        if payload.get('ok') is not True:
            code = payload.get('error')
            raise GraftcodeError(code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else 'worker_error')
        job = payload.get('job')
        if (not isinstance(job, dict) or not isinstance(job.get('job_id'), str) or not ID.fullmatch(job['job_id'])
                or ('job_id' in params and job['job_id'] != params['job_id'])):
            raise GraftcodeError('invalid_worker_response')
        return job

    def start(self, request_id: str, preset: str) -> dict:
        if not isinstance(request_id, str) or not ID.fullmatch(request_id) or not valid_preset(preset):
            raise ValueError('invalid request ID or preset identifier')
        return self._call('oasis_start', request_id=request_id, preset=preset)

    def _job(self, operation: str, job_id: str) -> dict:
        if not isinstance(job_id, str) or not ID.fullmatch(job_id):
            raise ValueError('invalid job ID')
        return self._call(operation, job_id=job_id)

    def status(self, job_id: str) -> dict:
        return self._job('oasis_status', job_id)

    def cancel(self, job_id: str) -> dict:
        return self._job('oasis_cancel', job_id)

    def result(self, job_id: str) -> dict:
        job = self._job('oasis_result', job_id)
        text, digest = job.get('csv'), job.get('csv_sha256')
        if (job.get('state') != 'completed' or not isinstance(text, str) or not isinstance(digest, str)
                or not TOKEN.fullmatch(digest)):
            raise GraftcodeError('artifact_integrity')
        try:
            actual = hashlib.sha256(text.encode('utf-8')).hexdigest()
        except UnicodeError:
            raise GraftcodeError('artifact_integrity') from None
        if not hmac.compare_digest(actual, digest):
            raise GraftcodeError('artifact_integrity')
        return job

    def close(self) -> None:
        if self._session:
            try:
                self._send('DELETE')
            except GraftcodeError:
                # Cleanup failure does not erase an already verified job result.
                pass
        self._session = self._version = None
        self._tools.clear()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Control the optional private Oasis Graftcode worker')
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--token-file', required=True, type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    start = commands.add_parser('start')
    start.add_argument('--request-id', required=True)
    start.add_argument('--preset', required=True, metavar='PRESET',
                       help='baseline, strengthened, or an operator-approved repo-* profile')
    for operation in ('status', 'cancel', 'result'):
        commands.add_parser(operation).add_argument('job_id')
    args = parser.parse_args(argv)
    client = None
    try:
        client = GraftcodeClient(args.endpoint, read_token(args.token_file))
        if args.command == 'start':
            result = client.start(args.request_id, args.preset)
        elif args.command == 'status':
            result = client.status(args.job_id)
        elif args.command == 'cancel':
            result = client.cancel(args.job_id)
        else:
            result = client.result(args.job_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except GraftcodeError as exc:
        print(f'Oasis remote: {exc}', file=sys.stderr)
    except (OSError, ValueError):
        print('Oasis remote: invalid endpoint, input or private token file', file=sys.stderr)
    finally:
        if client:
            client.close()
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
