"""The vendor receiver must fail closed before creating a job or state."""
import importlib.util
import json
import secrets
import sys
from pathlib import Path

RECEIVER = Path(__file__).resolve().parents[1] / 'integrations/graftcode/receiver/oasis_receiver.py'


def _receiver():
    spec = importlib.util.spec_from_file_location('oasis_receiver_test', RECEIVER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OasisWorker


def test_wrong_token_never_creates_worker_state(tmp_path, monkeypatch):
    real = secrets.token_hex(32)
    secret = tmp_path / 'private-token'
    secret.write_text(real + '\n', encoding='ascii')
    secret.chmod(0o600)
    state = tmp_path / 'no-state'
    monkeypatch.setenv('OASIS_REMOTE_TOKEN_FILE', str(secret))
    monkeypatch.setenv('OASIS_REMOTE_STATE_DIR', str(state))
    incorrect = secrets.token_hex(32)
    response = json.loads(_receiver().oasis_start(incorrect, '1' * 32, 'baseline'))
    assert response == {'protocol': 'oasis-worker-v1', 'ok': False, 'error': 'unauthorized'}
    assert not state.exists()


def test_missing_token_configuration_is_not_an_open_worker(monkeypatch):
    monkeypatch.delenv('OASIS_REMOTE_TOKEN_FILE', raising=False)
    response = json.loads(_receiver().oasis_status(secrets.token_hex(32), '1' * 32))
    assert response == {'protocol': 'oasis-worker-v1', 'ok': False, 'error': 'worker_unavailable'}


def test_gateway_numeric_values_do_not_cross_the_worker_boundary(tmp_path, monkeypatch):
    # The real Gateway's MCP schema also permits numeric primitives.
    token = secrets.token_hex(32)
    path = tmp_path / 'private-token'
    path.write_text(token + '\n', encoding='ascii')
    path.chmod(0o600)
    monkeypatch.setenv('OASIS_REMOTE_TOKEN_FILE', str(path))
    monkeypatch.delenv('OASIS_REMOTE_STATE_DIR', raising=False)
    response = json.loads(_receiver().oasis_status(token, 5))
    assert response == {'protocol': 'oasis-worker-v1', 'ok': False, 'error': 'invalid_request'}


def test_hosted_receiver_requires_all_operator_settings(tmp_path, monkeypatch):
    token = secrets.token_hex(32)
    secret = tmp_path / 'private-token'
    secret.write_text(token + '\n', encoding='ascii')
    secret.chmod(0o600)
    state = tmp_path / 'no-state'
    monkeypatch.setenv('OASIS_REMOTE_TOKEN_FILE', str(secret))
    monkeypatch.setenv('OASIS_REMOTE_STATE_DIR', str(state))
    monkeypatch.setenv('OASIS_REMOTE_PYTHON', sys.executable)
    monkeypatch.setenv('OASIS_REMOTE_TEAM_ID', 'team-example')
    monkeypatch.delenv('OASIS_REMOTE_PROFILE_FILE', raising=False)
    monkeypatch.delenv('OASIS_REMOTE_BUNDLE_DIR', raising=False)
    response = json.loads(_receiver().oasis_start(token, '1' * 32, 'baseline'))
    assert response == {'protocol': 'oasis-worker-v1', 'ok': False, 'error': 'worker_unavailable'}
    assert not state.exists()
