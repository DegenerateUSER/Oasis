import subprocess

import pytest

from tfmutate.remote_worker import RemoteWorker, WorkerError
from test_hosted_remote_worker import PRESET, _settle, provision as provision


@pytest.mark.parametrize('exit_code', [0, 7])
def test_exit_without_cleanup_record_interrupts_hosted_worker_until_reconciled(provision, monkeypatch, exit_code):
    options, _, _, _ = provision(count=1)
    original = subprocess.Popen

    def launch(command, *args, **kwargs):
        if command[1:3] == ['-m', 'tfmutate.gui.worker']:
            command = [command[0], '-c', f'raise SystemExit({exit_code})']
        return original(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', launch)
    started = RemoteWorker(**options)
    try:
        job_id = started.start('a' * 32, PRESET)['job_id']
        final = _settle(started, job_id)
        assert (final['state'], final.get('fault_code')) == ('interrupted', 'launch_uncertain')
        with pytest.raises(WorkerError, match='launch_uncertain'):
            started.start('b' * 32, PRESET)
    finally:
        started.close()
    restarted = RemoteWorker(**options)
    try:
        assert restarted.status(job_id)['state'] == 'interrupted'
        with pytest.raises(WorkerError, match='launch_uncertain'):
            restarted.start('c' * 32, PRESET)
    finally:
        restarted.close()
