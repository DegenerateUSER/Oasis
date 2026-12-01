"""Production worker preflight; never substitute this for the Linux image smoke."""
import importlib.util
from pathlib import Path
import textwrap

import pytest

LAUNCH = Path(__file__).resolve().parents[1] / 'integrations/graftcode/launch.py'


def _launch():
    spec = importlib.util.spec_from_file_location('oasis_graftcode_launch_test', LAUNCH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ps_fixture(path, body):
    path.write_text('#!/bin/sh\n' + textwrap.dedent(body), encoding='utf-8')
    path.chmod(0o700)
    return path


def test_readiness_refuses_missing_process_inspector(tmp_path):
    launch = _launch()
    with pytest.raises(launch.NotReady, match='/bin/ps'):
        launch.require_procps(tmp_path / 'absent-ps')


def test_readiness_refuses_a_non_procps_program(tmp_path):
    launch = _launch()
    fake = _ps_fixture(tmp_path / 'ps', "echo 'BusyBox ps'")
    with pytest.raises(launch.NotReady, match='procps'):
        launch.require_procps(fake)


def test_readiness_proves_the_exact_process_group_query(tmp_path):
    launch = _launch()
    fake = _ps_fixture(tmp_path / 'ps', '''\
        if [ "$1" = --version ]; then echo 'ps from procps-ng 4.0.2'; exit 0; fi
        if [ "$1" != -axo ] || [ "$2" != pid=,pgid=,stat= ]; then exit 2; fi
        printf '%s %s S\\n' "$PPID" "$PPID"
    ''')
    launch.require_procps(fake)
    fake = _ps_fixture(tmp_path / 'ps', '''\
        if [ "$1" = --version ]; then echo 'ps from procps-ng 4.0.2'; exit 0; fi
        printf 'invalid output\\n'
    ''')
    with pytest.raises(launch.NotReady, match='process-group'):
        launch.require_procps(fake)


def test_partial_hosted_configuration_cannot_fall_back_to_fixtures(tmp_path, monkeypatch):
    launch = _launch()
    scratch = tmp_path / 'scratch'
    scratch.mkdir(mode=0o700)
    for key in ('OASIS_REMOTE_TEAM_ID', 'OASIS_REMOTE_PROFILE_FILE', 'OASIS_REMOTE_BUNDLE_DIR'):
        monkeypatch.delenv(key, raising=False)
    assert launch.hosted_environment(scratch) == {}
    monkeypatch.setenv('OASIS_REMOTE_TEAM_ID', 'reviewed-team')
    with pytest.raises(launch.NotReady, match='hosted settings'):
        launch.hosted_environment(scratch)
