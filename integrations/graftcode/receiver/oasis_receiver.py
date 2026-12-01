"""Only this class is hosted by Graftcode; the regular Oasis install never imports it."""
import atexit as _atexit
import hmac as _hmac
import json as _json
import os as _os
import threading as _threading
from pathlib import Path as _Path

from tfmutate.graftcode_client import ERROR_CODE as _ERROR_CODE
from tfmutate.graftcode_client import HOSTED_ENV as _HOSTED_ENV
from tfmutate.graftcode_client import MAX_WORKER_PAYLOAD as _MAX_WORKER_PAYLOAD
from tfmutate.graftcode_client import PROTOCOL as _PROTOCOL
from tfmutate.graftcode_client import TOKEN as _TOKEN
from tfmutate.graftcode_client import read_token as _read_token

_worker = None
_lock = _threading.Lock()


def _config_path(name):
    path = _Path(_os.environ.get(name, ''))
    if not path.is_absolute():
        raise ValueError('worker configuration requires absolute paths')
    return path


def _get_worker():
    from tfmutate.remote_worker import RemoteWorker

    global _worker
    with _lock:
        if _worker is None:
            options = {}
            if any(name in _os.environ for name in _HOSTED_ENV):
                options = {'team_id': _os.environ.get(_HOSTED_ENV[0]),
                           'profile_file': _config_path(_HOSTED_ENV[1]),
                           'bundle_dir': _config_path(_HOSTED_ENV[2]),
                           'runtime_dir': _config_path('OASIS_REMOTE_RUNTIME_DIR')}
            _worker = RemoteWorker(_config_path('OASIS_REMOTE_STATE_DIR'),
                                   python_executable=_config_path('OASIS_REMOTE_PYTHON'), **options)
        return _worker


def _shutdown():
    global _worker
    with _lock:
        if _worker is not None:
            _worker.close()
            _worker = None


_atexit.register(_shutdown)


def _error(code):
    return _json.dumps({'protocol': _PROTOCOL, 'ok': False, 'error': code}, separators=(',', ':'))


def _authorize(token):
    try:
        expected = _read_token(_config_path('OASIS_REMOTE_TOKEN_FILE'))
    except (OSError, ValueError):
        return 'worker_unavailable'
    if not isinstance(token, str) or not _TOKEN.fullmatch(token) or not _hmac.compare_digest(token, expected):
        return 'unauthorized'
    return None


def _invoke(token, operation, *args):
    denied = _authorize(token)
    if denied:
        return _error(denied)
    if any(not isinstance(arg, str) for arg in args):
        return _error('invalid_request')
    try:
        from tfmutate.remote_worker import WorkerError
        worker = _get_worker()
    except (ImportError, OSError, ValueError, RuntimeError):
        return _error('worker_unavailable')
    try:
        controlled = {'start': worker.start, 'status': worker.status, 'cancel': worker.cancel, 'result': worker.result}
        job = controlled[operation](*args)
        text = _json.dumps({'protocol': _PROTOCOL, 'ok': True, 'job': job},
                           ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(text.encode('utf-8')) > _MAX_WORKER_PAYLOAD:
            return _error('result_too_large')
        return text
    except WorkerError as exc:
        return _error(exc.code if _ERROR_CODE.fullmatch(exc.code) else 'worker_error')
    except (KeyError, OSError, ValueError, TypeError, RuntimeError):
        # Neither private paths nor vendor-controlled exception text go over the wire.
        return _error('worker_error')


class OasisWorker:
    """Versioned, typed remote control; no arbitrary workspace or command input."""

    @staticmethod
    def oasis_start(token: str, request_id: str, preset: str) -> str:
        return _invoke(token, 'start', request_id, preset)

    @staticmethod
    def oasis_status(token: str, job_id: str) -> str:
        return _invoke(token, 'status', job_id)

    @staticmethod
    def oasis_cancel(token: str, job_id: str) -> str:
        return _invoke(token, 'cancel', job_id)

    @staticmethod
    def oasis_result(token: str, job_id: str) -> str:
        return _invoke(token, 'result', job_id)
