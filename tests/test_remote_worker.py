"""Provider-free integration tests for the remote worker boundary."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

import pytest


@pytest.fixture
def engine():
    if not shutil.which('terraform') or not shutil.which('git'):
        pytest.skip('native Terraform and Git are required')


def wait_for(worker, job_id, *states):
    deadline = time.monotonic() + 35
    snapshot = {}
    while time.monotonic() < deadline:
        snapshot = worker.status(job_id)
        if snapshot['state'] not in {'queued', 'running', 'cancelling'}:
            assert snapshot['state'] in states, snapshot
            return snapshot
        time.sleep(0.1)
    pytest.fail(f'job did not settle: {snapshot}')


def test_baseline_exports_one_surviving_real_mutant(tmp_path, engine):
    from tfmutate.remote_worker import RemoteWorker

    worker = RemoteWorker(tmp_path / 'state')
    try:
        started = worker.start('baseline-run-1', 'baseline')
        job_id = started['job_id']
        assert started['preset'] == 'baseline'
        completed = wait_for(worker, job_id, 'completed')
        result = worker.result(job_id)
        assert (result['job_id'], result['preset'], result['state']) == (job_id, 'baseline', 'completed')
        assert result['csv_redacted'] is True
        assert hashlib.sha256(result['csv'].encode('utf-8')).hexdigest() == result['csv_sha256']
        rows = list(csv.DictReader(io.StringIO(result['csv'])))
        assert len(rows) == 1
        row = rows[0]
        assert (row['operator_id'], row['file_mutated'], row['module_dir']) == ('MUT-RES-002', 'main.tf', '.')
        assert (row['original_value'], row['mutated_value'], row['test_status']) == ('2', '1', 'survived')
        assert not row['log_paths'] and not row['test_output_snippet']
        assert result['summary']['overall']['scored_mutants'] == 1
        assert result['summary']['overall']['survived'] == 1
        assert result['summary']['overall']['assertion_score'] == 0.0
        for snapshot in (started, completed, result):
            assert str(tmp_path) not in json.dumps(snapshot)
            assert not {'config', 'dataset_id', 'log_tail', 'error'} & snapshot.keys()
    finally:
        worker.close()


def test_strengthened_assertion_kills_the_real_mutant_and_survives_restart(tmp_path, engine):
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    root = tmp_path / 'state'
    worker = RemoteWorker(root)
    try:
        job_id = worker.start('strong-1', 'strengthened')['job_id']
        assert worker.start('strong-1', 'strengthened')['job_id'] == job_id
        completed = wait_for(worker, job_id, 'completed')
        assert completed == {'job_id': job_id, 'preset': 'strengthened', 'state': 'completed'}
        result = worker.result(job_id)
        assert result['summary']['overall']['killed_assert'] == 1
        assert result['summary']['overall']['assertion_score'] == 1.0
        assert next(csv.DictReader(io.StringIO(result['csv'])))['test_status'] == 'killed_assert'
    finally:
        worker.close()

    worker = RemoteWorker(root)
    try:
        assert worker.status(job_id) == worker.start('strong-1', 'strengthened') == worker.cancel(job_id) == completed
        assert worker.result(job_id) == result
        with pytest.raises(WorkerError, match='^request_conflict$'):
            worker.start('strong-1', 'baseline')
        assert len(list(root.glob('execution/jobs/*'))) == 1
    finally:
        worker.close()


def test_uncertain_launch_never_replays_or_allows_another_run(tmp_path, engine, monkeypatch):
    from tfmutate.gui.jobs import JobManager
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    root = tmp_path / 'state'
    real_submit = JobManager.submit

    def lose_acknowledgement(self, *args, **kwargs):
        real_submit(self, *args, **kwargs)
        raise OSError('/private/local/details')

    worker = RemoteWorker(root)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(JobManager, 'submit', lose_acknowledgement)
            with pytest.raises(WorkerError, match='^launch_uncertain$'):
                worker.start('lost-ack', 'baseline')
        interrupted = worker.start('lost-ack', 'baseline')
        assert interrupted['state'] == 'interrupted'
    finally:
        worker.close()

    worker = RemoteWorker(root)
    try:
        assert worker.start('lost-ack', 'baseline') == interrupted
        assert worker.status(interrupted['job_id']) == interrupted
        with pytest.raises(WorkerError, match='^launch_uncertain$'):
            worker.start('different-request', 'strengthened')
        assert len(list(root.glob('execution/jobs/*'))) == 1
    finally:
        worker.close()


def test_unexpected_fixture_row_never_reports_completed(tmp_path, engine, monkeypatch):
    from tfmutate import remote_worker

    # Still a valid, provider-free run with a valid manifest, but its mutant
    # row names a different resource than the fixed remote preset approves.
    monkeypatch.setattr(remote_worker, '_SOURCE', remote_worker._SOURCE.replace('"sample"', '"renamed"'))
    root = tmp_path / 'state'
    worker = remote_worker.RemoteWorker(root)
    try:
        job_id = worker.start('unexpected-row', 'baseline')['job_id']
        snapshot = wait_for(worker, job_id, 'completed', 'failed')
        private_job = json.loads(next(root.glob('execution/jobs/*/job.json')).read_text())
        assert private_job['state'] == 'completed'
        with pytest.raises(remote_worker.WorkerError, match='^artifact_unverified$'):
            worker.result(job_id)
        assert snapshot == {'job_id': job_id, 'preset': 'baseline', 'state': 'failed',
                            'fault_code': 'artifact_unverified'}
    finally:
        worker.close()


def test_rewritten_manifest_revokes_public_completion_even_after_restart(tmp_path, engine):
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    def snapshots(worker, job_id):
        return (worker.status(job_id), worker.start('rewrite-one', 'baseline'), worker.cancel(job_id))

    root = tmp_path / 'state'
    worker = RemoteWorker(root)
    try:
        job_id = worker.start('rewrite-one', 'baseline')['job_id']
        wait_for(worker, job_id, 'completed')
        artifacts = next(root.glob('execution/jobs/*/artifacts'))
        manifest = artifacts / 'results.manifest.json'
        body = json.loads(manifest.read_text())
        relative = next(key for key in body['artifacts_sha256'] if key.endswith('.log'))
        (artifacts / relative).write_text('/private/modified-evidence')
        del body['artifacts_sha256'][relative]
        manifest.write_text(json.dumps(body))
        with pytest.raises(WorkerError, match='^artifact_unverified$'):
            worker.result(job_id)
        before_restart = snapshots(worker, job_id)
    finally:
        worker.close()

    worker = RemoteWorker(root)
    try:
        with pytest.raises(WorkerError, match='^artifact_unverified$'):
            worker.result(job_id)
        failed = {'job_id': job_id, 'preset': 'baseline', 'state': 'failed', 'fault_code': 'artifact_unverified'}
        assert before_restart == snapshots(worker, job_id) == (failed,) * 3
    finally:
        worker.close()


def test_result_refuses_nonregular_raw_evidence(tmp_path, engine):
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    root = tmp_path / 'state'
    worker = RemoteWorker(root)
    try:
        job_id = worker.start('fifo-one', 'baseline')['job_id']
        wait_for(worker, job_id, 'completed')
        log = next(root.glob('execution/jobs/*/artifacts/results.raw/module-0000/*.log'))
        log.unlink()
        os.mkfifo(log)
        with pytest.raises(WorkerError, match='^artifact_unverified$'):
            worker.result(job_id)
    finally:
        worker.close()


def test_malformed_dataset_metadata_is_an_unverified_completion(tmp_path, engine):
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    root = tmp_path / 'state'
    worker = RemoteWorker(root)
    try:
        job_id = worker.start('malformed-metadata', 'baseline')['job_id']
        wait_for(worker, job_id, 'completed')
        private_job = json.loads(next(root.glob('execution/jobs/*/job.json')).read_text())
        (root / 'execution' / 'datasets' / (private_job['dataset_id'] + '.json')).write_text('[]')
        assert worker.status(job_id) == {'job_id': job_id, 'preset': 'baseline', 'state': 'failed',
                                         'fault_code': 'artifact_unverified'}
        with pytest.raises(WorkerError, match='^artifact_unverified$'):
            worker.result(job_id)
    finally:
        worker.close()


def test_invalid_requests_and_job_ids_never_create_fixtures(tmp_path):
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    root = tmp_path / 'state'
    worker = RemoteWorker(root)
    try:
        for invalid in ('../job', 'path/to/job', 'path\\to\\job', '%2F', 'a\0b', 'a' * 81, '', None):
            with pytest.raises(WorkerError, match='^invalid_request_id$'):
                worker.start(invalid, 'baseline')  # type: ignore[arg-type]
        for invalid in ('BASELINE', 'strengthened ', '../baseline', 'terraform test', [], None):
            with pytest.raises(WorkerError, match='^invalid_preset$'):
                worker.start('valid-request', invalid)  # type: ignore[arg-type]
        for method in (worker.status, worker.cancel, worker.result):
            for invalid in ('../job', 'path/to/job', 'path\\to\\job', 'a' * 33, '', None):
                with pytest.raises(WorkerError, match='^invalid_job_id$'):
                    method(invalid)  # type: ignore[arg-type]
            with pytest.raises(WorkerError, match='^unknown_job$'):
                method('0' * 32)
        assert not list((root / 'fixtures').iterdir())
        assert not list((root / 'execution' / 'jobs').iterdir())
    finally:
        worker.close()


def test_capacity_never_evicts_an_earlier_request(tmp_path, monkeypatch):
    from tfmutate import remote_worker

    monkeypatch.setattr(remote_worker, '_MAX_REQUESTS', 1)
    # The ledger must retain a known preflight failure as well as a completed
    # job. Use an empty executable PATH so this cap test needs no child process.
    tools = tmp_path / 'empty-path'
    tools.mkdir()
    monkeypatch.setenv('PATH', str(tools))
    root = tmp_path / 'state'
    worker = remote_worker.RemoteWorker(root)
    try:
        first = worker.start('first', 'baseline')
        assert (first['state'], first['fault_code']) == ('failed', 'worker_unavailable')
    finally:
        worker.close()
    worker = remote_worker.RemoteWorker(root)
    try:
        with pytest.raises(remote_worker.WorkerError, match='^capacity$'):
            worker.start('second', 'strengthened')
        assert worker.start('first', 'baseline') == first
        assert len(list((root / 'fixtures').iterdir())) == 1
    finally:
        worker.close()


def test_explicit_interpreter_scrubs_parent_environment_and_git_hooks(tmp_path, engine, monkeypatch):
    from tfmutate.remote_worker import RemoteWorker

    root = tmp_path / 'state'
    ambient_home = tmp_path / 'ambient-home'
    hooks = ambient_home / 'hooks'
    hooks.mkdir(parents=True)
    hook_marker = tmp_path / 'hook-ran'
    hook = hooks / 'pre-commit'
    hook.write_text(f'#!/bin/sh\n: > {shlex.quote(str(hook_marker))}\n')
    hook.chmod(0o700)
    git_config = ambient_home / '.gitconfig'
    git_config.write_text(f'[core]\n\thooksPath = "{hooks}"\n[commit]\n\tgpgSign = true\n')
    bad_config = ambient_home / 'terraform.rc'
    bad_config.write_text('not valid HCL!\n')
    for key, value in {
        'HOME': str(ambient_home), 'XDG_CONFIG_HOME': str(ambient_home),
        'GIT_CONFIG_GLOBAL': str(git_config), 'GIT_CONFIG_SYSTEM': str(git_config),
        'GIT_CONFIG_PARAMETERS': 'malformed-host-override', 'TF_CLI_CONFIG_FILE': str(bad_config),
        'TF_CLI_ARGS': '-an-invalid-terraform-option', 'TF_VAR_demo': 'synthetic-value',
        'AWS_SECRET_ACCESS_KEY': 'synthetic-value', 'HTTPS_PROXY': 'synthetic-value',
        'OASIS_REMOTE_TOKEN_FILE': 'synthetic-value', 'PYTHONPATH': 'untrusted-relative-path',
    }.items():
        monkeypatch.setenv(key, value)

    # This trusted test launcher checks the actual child environment, then
    # delegates to the real venv interpreter (which in turn runs native Terraform).
    marker = tmp_path / 'interpreter-used'
    launcher = tmp_path / 'external-python'
    launcher.write_text(f'''#!/bin/sh
set -eu
test "$HOME" != {shlex.quote(str(ambient_home))}
test "$GIT_CONFIG_GLOBAL" = /dev/null
test "$TF_CLI_CONFIG_FILE" != {shlex.quote(str(bad_config))}
test "$PYTHONPATH" != untrusted-relative-path
test -z "${{AWS_SECRET_ACCESS_KEY+x}}${{HTTPS_PROXY+x}}${{OASIS_REMOTE_TOKEN_FILE+x}}"
test -z "${{TF_CLI_ARGS+x}}${{TF_VAR_demo+x}}${{GIT_CONFIG_PARAMETERS+x}}${{GIT_CONFIG_SYSTEM+x}}"
: > {shlex.quote(str(marker))}
exec {shlex.quote(sys.executable)} "$@"
''')
    launcher.chmod(0o700)
    worker = RemoteWorker(root, python_executable=launcher)
    try:
        job_id = worker.start('env-isolation', 'strengthened')['job_id']
        wait_for(worker, job_id, 'completed')
        assert worker.result(job_id)['summary']['overall']['killed_assert'] == 1
        assert marker.is_file() and not hook_marker.exists()
        repo = root / 'fixtures' / job_id / 'oasis-fixture'
        assert not (repo / '.terraform' / 'providers').exists()
        assert 'command = plan' in (repo / 'main.tftest.hcl').read_text()
    finally:
        worker.close()


def test_cancel_restores_source_after_the_native_mutant_test(tmp_path, engine, monkeypatch):
    from tfmutate.remote_worker import RemoteWorker, WorkerError

    terraform = shutil.which('terraform')
    git = shutil.which('git')
    assert terraform and git
    marker = tmp_path / 'native-mutant-finished'
    bin_dir = tmp_path / 'approved-test-tools'
    bin_dir.mkdir()
    shim = bin_dir / 'terraform'
    # Run native Terraform, then hold its test command open while the mutant
    # remains written. This makes cancellation deterministic without faking results.
    shim.write_text(f'''#!/bin/sh
if [ "$1" = test ] && /usr/bin/grep -q 'count = 1' main.tf; then
    {shlex.quote(terraform)} "$@" || exit "$?"
    : > {shlex.quote(str(marker))}
    /bin/sleep 20
fi
exec {shlex.quote(terraform)} "$@"
''')
    shim.chmod(0o700)
    monkeypatch.setenv('PATH', str(bin_dir) + os.pathsep + os.environ['PATH'])
    root = tmp_path / 'state'
    worker = RemoteWorker(root)
    try:
        job_id = worker.start('cancelled-run', 'baseline')['job_id']
        deadline = time.monotonic() + 15
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.is_file(), worker.status(job_id)
        sandbox = root / 'fixtures' / job_id
        repo = sandbox / 'oasis-fixture'
        source = repo / 'main.tf'
        assert 'count = 1' in source.read_text()
        with pytest.raises(WorkerError, match='^busy$'):
            worker.start('concurrent-run', 'strengthened')
        with pytest.raises(WorkerError, match='^busy$'):
            RemoteWorker(root)
        assert worker.cancel(job_id)['state'] == 'cancelling'
        stopped = wait_for(worker, job_id, 'cancelled')
        assert worker.cancel(job_id) == stopped
        assert 'count = 2' in source.read_text()
        assert not (repo / '.terraform.lock.hcl').exists()
        readback = subprocess.run([git, '-C', str(repo), 'status', '--porcelain', '--untracked-files=no'],
                                  capture_output=True, text=True, check=True, timeout=5,
                                  env={'HOME': str(sandbox / 'home'), 'GIT_CONFIG_NOSYSTEM': '1',
                                       'GIT_CONFIG_GLOBAL': os.devnull})
        assert not readback.stdout
        with pytest.raises(WorkerError, match='^job_not_completed$'):
            worker.result(job_id)
    finally:
        worker.close()
