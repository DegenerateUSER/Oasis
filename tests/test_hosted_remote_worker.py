"""A reviewed synthetic, provider-free repo goes through the real worker lifecycle."""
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
from pathlib import Path

import pytest

from tfmutate.remote_worker import RemoteWorker, WorkerError
from tfmutate.runner import PINNED_VERSIONS

PRESET = 'repo-approved-v1'
REQUEST = '1' * 32
TEAM = 'team-example'


def _git(repo: Path, *args: str) -> str:
    binary = shutil.which('git')
    assert binary is not None
    env = {'PATH': os.defpath, 'HOME': str(repo), 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}
    return subprocess.check_output([binary, '-C', str(repo), '-c', 'core.hooksPath=/dev/null', *args],
                                   env=env, text=True, timeout=10).strip()


@pytest.fixture
def provision(tmp_path):
    def create(engine='terraform', *, budget=90, count=5, assertion=True, modules=1):
        binary = shutil.which(engine)
        if not binary:
            pytest.skip(f'{engine} not installed')
        assert binary is not None
        version = subprocess.check_output([binary, 'version'], text=True, timeout=5).splitlines()[0]
        if f' v{PINNED_VERSIONS[engine]}' not in version:
            pytest.skip(f'{engine} not pinned')
        repo = tmp_path / 'synthetic-input'
        repo.mkdir()
        source = ''.join(f'resource "terraform_data" "sample_{i}" {{\n  count = 2\n  input = "safe fixture"\n}}\n'
                         for i in range(count))
        checks = ''.join(f'  assert {{\n    condition = length(terraform_data.sample_{i}) == 2\n'
                         '    error_message = "Expected two local resources."\n  }\n' for i in range(count))
        files = []
        for index in range(modules):
            directory = repo if modules == 1 else repo / f'module-{index:02d}'
            (directory / 'tests').mkdir(parents=True)
            config, suite = directory / 'main.tf', directory / 'tests' / 'suite.tftest.hcl'
            config.write_text(source, encoding='utf-8')
            suite.write_text('run "local_plan" {\n  command = plan\n'
                             + (checks if assertion else '') + '}\n', encoding='utf-8')
            files.extend(str(path.relative_to(repo)) for path in (config, suite))
        _git(repo, 'init', '--quiet', '--template=', '--initial-branch=approved')
        _git(repo, 'add', '--', *files)
        _git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
             'commit', '--quiet', '-m', 'Reviewed synthetic local fixture')
        revision = _git(repo, 'rev-parse', 'HEAD')
        bundles = tmp_path / 'bundles'
        bundles.mkdir()
        temporary_bundle = bundles / 'fixture.bundle'
        _git(repo, 'bundle', 'create', str(temporary_bundle), 'refs/heads/approved')
        digest = hashlib.sha256(temporary_bundle.read_bytes()).hexdigest()
        bundle = bundles / (digest + '.bundle')
        temporary_bundle.rename(bundle)
        conf = {'version': 1, 'team_id': TEAM, 'profiles': {PRESET: {
            'github_repository_id': '123456789', 'commit_sha': revision, 'bundle_sha256': digest,
            'engine': engine, 'target_dir': '.', 'test_directory': 'tests', 'operators': ['MUT-RES-002'],
            'limits': {'budget_seconds': budget, 'max_mutants': count * modules + 1, 'timeout_seconds': 10,
                       'init_timeout_seconds': 10},
        }}}
        profile_file = tmp_path / 'profiles.json'
        profile_file.write_text(json.dumps(conf), encoding='utf-8')
        profile_file.chmod(0o444)
        bundles.chmod(0o555)
        bundle.chmod(0o444)
        scratch = tmp_path / 'scratch'
        scratch.mkdir(mode=0o700)
        return {'state_dir': tmp_path / 'state', 'runtime_dir': scratch, 'profile_file': profile_file,
                'bundle_dir': bundles, 'team_id': TEAM}, conf, repo, bundle
    return create


def _settle(worker, job_id, *, timeout=30,
            until=lambda job: job['state'] in {'completed', 'failed', 'cancelled', 'interrupted'}):
    deadline = time.monotonic() + timeout
    snapshot = {}
    while time.monotonic() < deadline:
        snapshot = worker.status(job_id)
        if until(snapshot):
            return snapshot
        time.sleep(0.025)
    raise AssertionError(f'worker did not reach expected state: {snapshot}')


def _replace_config(path, value):
    path.chmod(0o600)
    path.write_text(json.dumps(value), encoding='utf-8')
    path.chmod(0o444)


@pytest.mark.parametrize('engine', ['terraform', 'tofu'])
def test_approved_bundle_run_returns_verified_redacted_result_after_restart(provision, engine):
    options, conf, source, bundle = provision(engine)
    source_bytes = (source / 'main.tf').read_bytes()
    bundle_bytes = bundle.read_bytes()
    worker = RemoteWorker(**options)
    try:
        started = worker.start(REQUEST, PRESET)
        job_id = started['job_id']
        assert worker.start(REQUEST, PRESET)['job_id'] == job_id
        with pytest.raises(WorkerError, match='^invalid_preset$'):
            worker.start('2' * 32, 'baseline')
        done = _settle(worker, job_id)
        assert done['state'] == 'completed', done
        assert done['source'] == {'github_repository_id': '123456789',
                                  'commit_sha': conf['profiles'][PRESET]['commit_sha'], 'engine': engine}
        assert done['progress']['modules_completed'] == done['progress']['modules_total'] == 1
        assert done['progress']['completed'] == done['progress']['total'] == 5
        assert done['progress']['eta_seconds'] is None
        assert 'csv' not in done and 'summary' not in done
        result = worker.result(job_id)
        assert hashlib.sha256(result['csv'].encode()).hexdigest() == result['csv_sha256']
        rows = list(csv.DictReader(io.StringIO(result['csv'])))
        assert len(rows) == 5 and {row['test_status'] for row in rows} == {'killed_assert'}
        assert all(not row[field] for row in rows for field in (
            'original_value', 'mutated_value', 'test_output_snippet', 'log_paths', 'resource_or_var'))
        assert result['summary']['overall']['killed_assert'] == 5
        assert not any(options['runtime_dir'].iterdir())
        assert (source / 'main.tf').read_bytes() == source_bytes and bundle.read_bytes() == bundle_bytes
    finally:
        worker.close()
    # Reapproval/drift must never rewrite an idempotent historical run.
    replacement = dict(conf['profiles'][PRESET])
    conf['profiles'] = {'repo-replacement': replacement}
    _replace_config(options['profile_file'], conf)
    reopened = RemoteWorker(**options)
    try:
        assert reopened.start(REQUEST, PRESET)['job_id'] == job_id
        assert reopened.result(job_id)['csv_sha256'] == result['csv_sha256']
        with pytest.raises(WorkerError, match='^invalid_preset$'):
            reopened.start('3' * 32, PRESET)
        conf['profiles'][PRESET] = {**replacement, 'github_repository_id': '987654321'}
    finally:
        reopened.close()
    _replace_config(options['profile_file'], conf)
    reopened = RemoteWorker(**options)
    try:
        with pytest.raises(WorkerError, match='^profile_changed$'):
            reopened.start('4' * 32, PRESET)
    finally:
        reopened.close()


def test_wrong_team_and_fixture_mode_cannot_reuse_hosted_state(provision):
    options, conf, _, _ = provision(count=1)
    worker = RemoteWorker(**options)
    worker.close()
    with pytest.raises(WorkerError, match='^state_unavailable$'):
        RemoteWorker(options['state_dir'])
    conf['team_id'] = 'other-team'
    _replace_config(options['profile_file'], conf)
    with pytest.raises(WorkerError, match='^state_unavailable$'):
        RemoteWorker(**{**options, 'team_id': 'other-team'})


def test_hosted_completed_record_cannot_imply_another_repo_identity(provision):
    options, _, _, _ = provision(count=1)
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        result = _settle(worker, job_id)
        assert result['state'] == 'completed', result
    finally:
        worker.close()
    ledger = options['state_dir'] / 'requests.json'
    saved = json.loads(ledger.read_text(encoding='utf-8'))
    saved['requests'][REQUEST]['profile']['github_repository_id'] = '987654321'
    ledger.write_text(json.dumps(saved), encoding='utf-8')
    with pytest.raises(WorkerError, match='^state_unavailable$'):
        RemoteWorker(**options)


def test_completed_hosted_report_is_reverified_after_restart(provision):
    options, _, _, _ = provision(count=1)
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        done = _settle(worker, job_id)
        assert done['state'] == 'completed', done
    finally:
        worker.close()
    jobs = list((options['state_dir'] / 'execution' / 'jobs').iterdir())
    assert len(jobs) == 1
    artifact = jobs[0] / 'artifacts' / 'results.summary.json'
    artifact.write_bytes(artifact.read_bytes() + b'\n')
    reopened = RemoteWorker(**options)
    try:
        for snapshot in (reopened.status(job_id), reopened.start(REQUEST, PRESET), reopened.cancel(job_id)):
            assert snapshot['state'] == 'failed' and snapshot['fault_code'] == 'artifact_unverified'
            assert snapshot['progress']['phase'] == 'failed' and snapshot['progress']['job_eta_seconds'] is None
        with pytest.raises(WorkerError, match='^artifact_unverified$'):
            reopened.result(job_id)
    finally:
        reopened.close()


def test_wall_budget_expires_without_publishing_or_retaining_source(provision, tmp_path, monkeypatch):
    options, _, _, _ = provision(budget=1)
    native = shutil.which('terraform')
    assert native is not None
    tools = tmp_path / 'approved-slow-engine'
    tools.mkdir()
    launcher = tools / 'terraform'
    launcher.write_text(f'''#!/bin/sh
if [ "$1" = test ]; then /bin/sleep 5; fi
exec {shlex.quote(native)} "$@"
''')
    launcher.chmod(0o700)
    monkeypatch.setenv('PATH', str(tools) + os.pathsep + os.environ['PATH'])
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        done = _settle(worker, job_id)
        assert (done['state'], done['fault_code']) == ('failed', 'budget_exhausted'), done
        assert not any(options['runtime_dir'].iterdir())
        with pytest.raises(WorkerError, match='^job_not_completed$'):
            worker.result(job_id)
    finally:
        worker.close()


def test_cancel_during_local_bundle_staging_is_confirmed_after_cleanup(provision, tmp_path, monkeypatch):
    options, _, _, bundle = provision(count=1)
    original = bundle.read_bytes()
    native = shutil.which('git')
    assert native is not None
    tools = tmp_path / 'approved-git-shim'
    tools.mkdir()
    gate = tmp_path / 'entered-bundle-import'
    argv = ['/usr/bin/arch', '-arm64', native] if sys.platform == 'darwin' else [native]
    wrapper = tools / 'git'
    wrapper.write_text(f'''#!/bin/sh
for arg in "$@"; do
  if [ "$arg" = index-pack ]; then
    : > {shlex.quote(str(gate))}
    /bin/sleep 10
    exit 1
  fi
done
exec {shlex.join(argv)} "$@"
''')
    wrapper.chmod(0o700)
    monkeypatch.setenv('PATH', str(tools) + os.pathsep + os.environ['PATH'])
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        prep = _settle(worker, job_id, until=lambda value: gate.exists() or value['state'] == 'failed')
        assert gate.exists() and prep['progress']['phase'] == 'preparing_source', prep
        worker.cancel(job_id)
        done = _settle(worker, job_id)
        assert done['state'] == 'cancelled', done
        assert not any(options['runtime_dir'].iterdir()) and original == bundle.read_bytes()
    finally:
        worker.close()


@pytest.mark.parametrize(('git_step', 'next_step', 'stop'), [
    ('index-pack', 'cat-file', 'cancel'),  # bounded stdout read
    ('fsck', 'checkout', 'budget'),       # silent Git command
])
def test_staging_stops_waiting_for_git_that_ignores_interrupt(
        provision, tmp_path, monkeypatch, git_step, next_step, stop):
    options, _, source, bundle = provision(count=1, budget=3 if stop == 'budget' else 90)
    original = bundle.read_bytes(), (source / 'main.tf').read_bytes()
    native = shutil.which('git')
    assert native is not None
    argv = ['/usr/bin/arch', '-arm64', native] if sys.platform == 'darwin' else [native]
    tools = tmp_path / 'paced-native-git'
    tools.mkdir()
    entered, advanced = tmp_path / 'git-entered', tmp_path / 'git-advanced'
    shim = tools / 'git'
    shim.write_text(f'''#!/bin/sh
for arg in "$@"; do
    case "$arg" in
        {git_step}) trap '' INT; : > {shlex.quote(str(entered))}; /bin/sleep 8 ;;
        {next_step}) : > {shlex.quote(str(advanced))} ;;
    esac
done
exec {shlex.join(argv)} "$@"
''')
    shim.chmod(0o700)
    monkeypatch.setenv('PATH', str(tools) + os.pathsep + os.environ['PATH'])
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        in_git = _settle(worker, job_id, timeout=5, until=lambda job: entered.exists() or job['state'] == 'failed')
        assert entered.exists() and in_git['progress']['phase'] == 'preparing_source', in_git
        if stop == 'cancel':
            worker.cancel(job_id)
        done = _settle(worker, job_id, timeout=5)
        if stop == 'cancel':
            assert done['state'] == 'cancelled', done
        else:
            assert (done['state'], done['fault_code']) == ('failed', 'budget_exhausted'), done
        assert not advanced.exists()
        assert not any(options['runtime_dir'].iterdir())
        assert (bundle.read_bytes(), (source / 'main.tf').read_bytes()) == original
        with pytest.raises(WorkerError, match='^job_not_completed$'):
            worker.result(job_id)
    finally:
        worker.close()


def test_whole_testing_estimate_uses_three_actually_finished_modules(provision, tmp_path, monkeypatch):
    options, _, _, _ = provision(count=1, modules=4)
    native = shutil.which('terraform')
    assert native is not None
    tools = tmp_path / 'paced-native-engine'
    tools.mkdir()
    gate = tmp_path / 'fourth-module-initializing'
    shim = tools / 'terraform'
    shim.write_text(f'''#!/bin/sh
case "$1" in
  init)
    if [ "${{PWD##*/}}" = module-03 ]; then
      : > {shlex.quote(str(gate))}
    fi
    /bin/sleep 0.45
    ;;
esac
exec {shlex.quote(native)} "$@"
''')
    shim.chmod(0o700)
    monkeypatch.setenv('PATH', str(tools) + os.pathsep + os.environ['PATH'])
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        snapshot = _settle(worker, job_id, until=lambda job: gate.is_file() or job['state'] == 'failed')
        assert gate.is_file() and snapshot['state'] == 'running', snapshot
        progress = snapshot['progress']
        assert (progress['modules_completed'], progress['modules_total']) == (3, 4)
        assert progress['job_eta_samples'] == 3 and progress['job_eta_seconds'] > 0, progress
        assert progress['eta_seconds'] is None
        done = _settle(worker, job_id)
        assert done['state'] == 'completed' and done['progress']['job_eta_seconds'] is None, done
        assert worker.result(job_id)['summary']['overall']['killed_assert'] == 4
    finally:
        worker.close()


def test_cancel_hosted_job_with_real_eta_and_remove_ephemeral_source(provision, tmp_path, monkeypatch):
    options, _, source, bundle = provision()
    native = shutil.which('terraform')
    assert native is not None
    bin_dir = tmp_path / 'approved-tool-shim'
    bin_dir.mkdir()
    gate = tmp_path / 'entered-fourth-mutant'
    shim = bin_dir / 'terraform'
    shim.write_text(f'''#!/bin/sh
if [ "$1" = test ] && /usr/bin/awk '/resource "terraform_data" "sample_3"/{{getline; if ($3 == 1) found=1}} END {{exit !found}}' main.tf; then
    : > {shlex.quote(str(gate))}
    /bin/sleep 15
fi
exec {shlex.quote(native)} "$@"
''')
    shim.chmod(0o700)
    monkeypatch.setenv('PATH', str(bin_dir) + os.pathsep + os.environ['PATH'])
    original = (source / 'main.tf').read_bytes()
    checksum = hashlib.sha256(bundle.read_bytes()).hexdigest()
    worker = RemoteWorker(**options)
    try:
        job_id = worker.start(REQUEST, PRESET)['job_id']
        active = _settle(worker, job_id, until=lambda job: gate.is_file() or job['state'] == 'failed')
        assert gate.is_file(), active
        assert active['progress']['phase'] == 'mutating'
        assert active['progress']['completed'] == 3 and active['progress']['total'] == 5
        assert active['progress']['eta_seconds'] >= 1 and active['progress']['eta_samples'] == 3
        assert worker.cancel(job_id)['progress']['eta_seconds'] is None
        done = _settle(worker, job_id)
        assert done['state'] == 'cancelled', done
        with pytest.raises(WorkerError, match='^job_not_completed$'):
            worker.result(job_id)
        assert not any(options['runtime_dir'].iterdir())
        assert (source / 'main.tf').read_bytes() == original
        assert hashlib.sha256(bundle.read_bytes()).hexdigest() == checksum
    finally:
        worker.close()
