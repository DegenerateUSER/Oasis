"""Additive hosted client contract without changing the four MCP tools."""
import pytest

from tfmutate.graftcode_client import GraftcodeClient


def test_client_can_start_only_documented_profile_or_fixture_identifier(monkeypatch):
    client = GraftcodeClient('http://127.0.0.1:16411/mcp', 'a' * 64)
    calls = []

    def record(name, **args):
        calls.append((name, args))
        return {'job_id': 'b' * 32}

    monkeypatch.setattr(client, '_call', record)
    assert client.start('a' * 32, 'repo-approved-v1')['job_id'] == 'b' * 32
    assert calls == [('oasis_start', {'request_id': 'a' * 32, 'preset': 'repo-approved-v1'})]
    for value in ('repo-', 'repo-a/b', '../repo-approved-v1', 'repo-ABC', 'repo-' + 'a' * 45, None, []):
        with pytest.raises(ValueError):
            client.start('a' * 32, value)  # type: ignore[arg-type] -- invalid dynamic input
    assert len(calls) == 1
