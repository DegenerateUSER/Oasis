"""Local, provider-free regression checks for job records and source restoration."""
import json
import os

import pytest

from test_gui_descendants import inject_worker, wait_until
from test_gui_jobs import job_body, synthetic_engine as synthetic_engine, wait_for
from test_gui_validation import git, tiny_repo as tiny_repo
from tfmutate.gui import jobs
from tfmutate.gui.store import ID, DatasetStore, write_json


@pytest.mark.parametrize('filename', ['job.json', 'request.json'])
def test_initial_metadata_failure_is_not_published_and_allows_restart(
        tmp_path, tiny_repo, synthetic_engine, monkeypatch, filename):
    store = DatasetStore(tmp_path / 'state', sources={})
    manager = jobs.JobManager(store)
    original = jobs.write_json

    def fail_initial_write(path, value):
        if path.name == filename:
            raise OSError('simulated initial metadata write failure')
        original(path, value)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(jobs, 'write_json', fail_initial_write)
            with pytest.raises(OSError, match='initial metadata write failure'):
                manager.submit(job_body(tiny_repo))
        assert not any(ID.fullmatch(path.name) for path in manager.root.iterdir())
        assert manager.list() == []
        assert manager._process is None
    finally:
        manager.close()

    reopened = jobs.JobManager(store)
    try:
        assert reopened.list() == []
        job = reopened.submit(job_body(tiny_repo))
        ended = wait_for(reopened, job['id'], lambda value: value['state'] not in jobs.ACTIVE)
        assert ended is not None and ended['state'] == 'completed'
    finally:
        reopened.close()


def test_restart_ignores_only_recognizable_legacy_prelaunch_debris(tmp_path):
    store = DatasetStore(tmp_path / 'state', sources={})
    root = store.root / 'jobs'
    legacy = root / ('a' * 32)
    legacy.mkdir(parents=True)
    partial_file = legacy / '.job.json.abcd1234'
    partial_file.write_text('{')
    previous = root / ('b' * 32)
    previous.mkdir()
    write_json(previous / 'job.json', {'id': previous.name, 'state': 'queued',
                                       'created_at': '2026-01-01T00:00:00Z'})
    manager = jobs.JobManager(store)
    try:
        assert [(job['id'], job['state']) for job in manager.list()] == [(previous.name, 'interrupted')]
        assert json.loads((previous / 'job.json').read_text())['state'] == 'interrupted'
        assert partial_file.read_text() == '{'  # Retain it for inspection; never repair data by deleting it.
    finally:
        manager.close()

    (legacy / 'console.log').write_text('worker may have started')
    with pytest.raises(FileNotFoundError):
        jobs.JobManager(store)


def test_first_sigint_during_a_restoration_write_never_truncates_source(
        tmp_path, tiny_repo, synthetic_engine, monkeypatch):
    control = tmp_path / 'restoration-control'
    control.mkdir()
    target = tiny_repo / 'main.tf'
    before = target.read_bytes()
    monkeypatch.setenv('OASIS_RESTORATION_TEST_CONTROL', os.fspath(control))
    monkeypatch.setenv('OASIS_RESTORATION_TEST_FILE', os.fspath(target))
    # The real worker receives its first SIGINT after the restoration write starts.
    # Pause the byte write between truncation and its suffix; normal finally logic
    # still owns the write. The synthetic executable never invokes cloud providers.
    inject_worker(monkeypatch, '''import os, pathlib, signal, sys, time
from tfmutate.gui import worker
control = pathlib.Path(os.environ['OASIS_RESTORATION_TEST_CONTROL'])
target = pathlib.Path(os.environ['OASIS_RESTORATION_TEST_FILE'])
before = target.read_bytes()
write_bytes = pathlib.Path.write_bytes
install = signal.signal

def observe_sigint(signum, handler):
    if signum != signal.SIGINT or not callable(handler):
        return install(signum, handler)
    def observed(*args):
        try:
            return handler(*args)
        finally:
            (control / 'sigint-seen').touch()
    return install(signum, observed)

def split_restoration(path, data):
    if path != target or data != before or not (b'count = 1' in path.read_bytes()):
        return write_bytes(path, data)
    with path.open('wb') as stream:
        stream.write(data[:8])
        stream.flush()
        (control / 'restoring').touch()
        until = time.monotonic() + 12
        while not (control / 'continue').exists():
            if time.monotonic() >= until:
                raise AssertionError('restore test callback was not released')
            time.sleep(0.01)
        stream.write(data[8:])
    return len(data)

signal.signal = observe_sigint
pathlib.Path.write_bytes = split_restoration
worker.run(pathlib.Path(sys.argv[1]))
''')
    manager = jobs.JobManager(DatasetStore(tmp_path / 'state', sources={}))
    try:
        job = manager.submit(job_body(tiny_repo, budget_seconds=30))
        wait_until(lambda: (control / 'restoring').exists(), seconds=10)
        assert target.read_bytes() == before[:8]
        assert manager.cancel(job['id'])['state'] == 'cancelling'
        wait_until(lambda: (control / 'sigint-seen').exists(), seconds=5)
        (control / 'continue').touch()
        ended = wait_for(manager, job['id'], lambda value: value['state'] not in jobs.ACTIVE)
        assert target.read_bytes() == before, ended
        assert ended is not None and ended['state'] == 'cancelled' and ended['dataset_id'] is None, ended
        assert git(tiny_repo, 'status', '--porcelain', '--untracked-files=no').stdout == ''
    finally:
        (control / 'continue').touch()
        manager.close()


def test_cancel_during_process_inspection_does_not_interrupt_the_probe(
        tmp_path, tiny_repo, synthetic_engine, monkeypatch):
    before = (tiny_repo / 'main.tf').read_bytes()
    probe = tmp_path / 'paused_ps.py'
    probe.write_text('''import os, pathlib, signal, sys, time
control = pathlib.Path(__file__).parent
signal.signal(signal.SIGINT, signal.SIG_DFL)
(control / 'probe-group.tmp').write_text(str(os.getpgrp()))
(control / 'probe-group.tmp').replace(control / 'probe-group')
while not (control / 'resume-probe').exists():
    time.sleep(0.01)
os.execv(sys.argv[1], sys.argv[1:])
''')
    monkeypatch.setenv('OASIS_TEST_PS_GATE', os.fspath(probe))
    inject_worker(monkeypatch, '''import os, pathlib, subprocess, sys
from tfmutate.gui import worker
launch = subprocess.Popen
def delayed_probe(argv, *args, **kwargs):
    if argv[0] == '/bin/ps' and not pathlib.Path(os.environ['OASIS_TEST_PS_GATE']).with_name('probe-group').exists():
        argv = [sys.executable, os.environ['OASIS_TEST_PS_GATE'], *argv]
    return launch(argv, *args, **kwargs)
subprocess.Popen = delayed_probe
worker.run(pathlib.Path(sys.argv[1]))
''')
    manager = jobs.JobManager(DatasetStore(tmp_path / 'state', sources={}))
    try:
        job = manager.submit(job_body(tiny_repo, budget_seconds=30))
        wait_until(lambda: (tmp_path / 'probe-group').exists(), seconds=10)
        assert manager._process is not None
        probe_group = int((tmp_path / 'probe-group').read_text())
        worker_group = manager._process.pid
        assert manager.cancel(job['id'])['state'] == 'cancelling'
        (tmp_path / 'resume-probe').touch()
        ended = wait_for(manager, job['id'], lambda value: value['state'] not in jobs.ACTIVE)
        assert ended is not None and ended['state'] == 'cancelled', ended
        assert probe_group != worker_group
        assert (tiny_repo / 'main.tf').read_bytes() == before
    finally:
        (tmp_path / 'resume-probe').touch()
        manager.close()
