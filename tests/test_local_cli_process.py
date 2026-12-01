"""Exercise the local CLI process boundary with bounded synthetic children."""
import errno
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='POSIX process supervision')


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin killpg can return EPERM for a zombie-only group')
def test_group_that_exited_before_signal_is_confirmed_stopped():
    from tfmutate.local_cli_process import _signal_group

    with subprocess.Popen(['/usr/bin/true'], start_new_session=True) as child:
        deadline = time.monotonic() + 3
        while True:
            row = subprocess.run(['/bin/ps', '-p', str(child.pid), '-o', 'pgid=,stat='],
                                 capture_output=True, text=True, timeout=2).stdout.split()
            if len(row) == 2 and int(row[0]) == child.pid and row[1].startswith('Z'):
                break
            assert time.monotonic() < deadline, row
            time.sleep(0.01)
        _signal_group(child.pid, signal.SIGINT)
        assert child.wait(timeout=2) == 0


def test_group_signal_eperm_with_live_child_remains_unconfirmed(monkeypatch):
    from tfmutate.local_cli_process import CleanupUnconfirmed, _signal_group

    def denied(*args):
        raise PermissionError(errno.EPERM, 'synthetic signal denial')

    with subprocess.Popen(['/bin/sleep', '10'], start_new_session=True) as child:
        try:
            monkeypatch.setattr(os, 'killpg', denied)
            with pytest.raises(CleanupUnconfirmed):
                _signal_group(child.pid, signal.SIGINT)
            assert child.poll() is None
        finally:
            child.terminate()
            child.wait(timeout=2)


_GATEWAY_SETUP = '''
import os, pathlib, socket, sys
assert pathlib.Path.cwd() == pathlib.Path(os.environ['EXPECTED_CWD'])
assert os.getpgrp() == os.getpid()
assert 'OASIS_PARENT_ONLY' not in os.environ
s = socket.socket(fileno=int(os.environ['CHANNEL']))
s.settimeout(6)
'''
_WORKER_SETUP = '''
import os, pathlib, socket
assert pathlib.Path.cwd() == pathlib.Path(os.environ['EXPECTED_CWD'])
assert os.getpgrp() == os.getpid()
assert 'OASIS_PARENT_ONLY' not in os.environ
assert os.pread(int(os.environ['LOCK_FD']), 4, 0) == b'lock'
s = socket.socket(fileno=int(os.environ['CHANNEL']))
s.settimeout(6)
'''
_DISPATCH = "s.sendall(b'evaluate\\n')\n"
_START = '''
assert s.makefile('rb').readline() == b'evaluate\\n'
pathlib.Path('started.tmp').write_text(f'{os.getpid()}\\n')
pathlib.Path('started.tmp').rename('started')
'''
_COMPLETE = '''
pathlib.Path('result.json').write_text('{}')
s.sendall(b'ack\\n')
'''
_RECEIPT = '''
assert s.makefile('rb').readline() == b'ack\\n'
pathlib.Path('dispatch-complete').write_bytes(b'oasis-cli-graftcode-v1\\n')
'''
_WAIT = '''
import time
def wait_for(name):
    deadline = time.monotonic() + 4
    while not pathlib.Path(name).exists():
        assert time.monotonic() < deadline, name
        time.sleep(0.01)
'''
_RESTORE_ON_INTERRUPT = '''
import signal, time
signal.alarm(8)
def restore(signum, frame):
    with pathlib.Path('worker-int').open('a') as record:
        record.write('interrupt\\n')
    time.sleep(0.15)
    pathlib.Path('restored').write_text('restored')
    raise SystemExit(19)
signal.signal(signal.SIGINT, restore)
'''
_ENGINE = '''
import os, pathlib, signal, time
signal.alarm(8)
def interrupt(signum, frame):
    pathlib.Path('engine-int').touch()
def terminate(signum, frame):
    pathlib.Path('engine-term').write_text(pathlib.Path('restored').read_text())
signal.signal(signal.SIGINT, interrupt)
signal.signal(signal.SIGTERM, terminate)
pathlib.Path('engine.tmp').write_text(str(os.getpid()))
pathlib.Path('engine.tmp').rename('engine')
time.sleep(8)  # Deliberately require KILL after recording TERM.
'''
_RUN_ENGINE = f'''
import subprocess, sys
subprocess.Popen([sys.executable, '-c', {_ENGINE!r}])
time.sleep(8)
'''


def _bootstrap(evaluator, ending):
    evaluator_setup = _WORKER_SETUP.replace('os.getpgrp() == os.getpid()', 'os.getpgrp() != os.getpid()')
    return _WAIT + f'''
import signal, subprocess, sys
signal.alarm(8)
signal.signal(signal.SIGINT, lambda *_: pathlib.Path('bootstrap-int').touch())
child = subprocess.Popen([sys.executable, '-c', {evaluator_setup + evaluator!r}],
                         pass_fds=(s.fileno(), int(os.environ['LOCK_FD'])))
{ending}
'''


def _live(pid):
    state = subprocess.run(['/bin/ps', '-o', 'stat=', '-p', str(pid)],
                           capture_output=True, timeout=2, text=True).stdout.strip()
    return bool(state and not state.startswith('Z'))


@pytest.fixture
def run_pair(tmp_path, monkeypatch):
    monkeypatch.setenv('OASIS_PARENT_ONLY', 'not inherited')
    gateway_dir = tmp_path / 'gateway'
    worker_dir = tmp_path / 'worker'
    gateway_dir.mkdir()
    worker_dir.mkdir()
    with (tmp_path / 'lock').open('w+b', buffering=0) as lock:
        # Also close at teardown if a failing test never reaches supervise.
        channel = socket.socketpair()
        lock.write(b'lock')

        def run(gateway, worker, *, budget=3):
            from tfmutate.local_cli_process import _latched_interrupts, supervise

            with _latched_interrupts() as interrupted:
                supervise(
                    [sys.executable, '-c', _GATEWAY_SETUP + gateway],
                    [sys.executable, '-c', _WORKER_SETUP + worker] if isinstance(worker, str) else worker,
                    gateway_dir=gateway_dir, worker_dir=worker_dir,
                    gateway_env={'CHANNEL': str(channel[0].fileno()), 'EXPECTED_CWD': str(gateway_dir),
                                 'LOCK_FD': str(lock.fileno())},
                    worker_env={'CHANNEL': str(channel[1].fileno()), 'EXPECTED_CWD': str(worker_dir),
                                'LOCK_FD': str(lock.fileno())},
                    channel=channel, locks=(lock.fileno(),), budget=budget, interrupted=interrupted,
                )

        try:
            yield run, gateway_dir, worker_dir, channel, lock
        finally:
            for endpoint in channel:
                endpoint.close()


def test_accepts_socket_dispatch_and_receipt_only_after_ack(run_pair):
    run, gateway_dir, worker_dir, channel, lock = run_pair
    gateway = '''
try:
    os.fstat(int(os.environ['LOCK_FD']))
except OSError:
    pass
else:
    raise AssertionError('Gateway received the evaluator lock')
print('private Gateway stdout')
print('private Gateway stderr', file=sys.stderr)
'''
    run(gateway + _DISPATCH + _RECEIPT, _START + _COMPLETE)

    assert (worker_dir / 'result.json').read_text() == '{}'
    assert (gateway_dir / 'dispatch-complete').read_bytes() == b'oasis-cli-graftcode-v1\n'
    assert [endpoint.fileno() for endpoint in channel] == [-1, -1]
    assert os.pread(lock.fileno(), 4, 0) == b'lock'
    log = gateway_dir / 'gateway.log'
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert sorted(log.read_text().splitlines()) == ['private Gateway stderr', 'private Gateway stdout']


@pytest.mark.parametrize(('gateway_exit', 'worker_exit', 'message'), [
    (42, 0, 'Gateway exited with status 42'),
    (0, 43, 'evaluator exited with status 43'),
])
def test_receipt_does_not_override_nonzero_exit(run_pair, gateway_exit, worker_exit, message):
    from tfmutate.local_cli_process import GatewayRunError

    run, gateway_dir, worker_dir, _, _ = run_pair
    gateway = _DISPATCH + _RECEIPT + f'sys.exit({gateway_exit})\n'
    worker = _WAIT + _START + _COMPLETE + f'''
import sys
wait_for('../gateway/dispatch-complete')
sys.exit({worker_exit})
'''
    with pytest.raises(GatewayRunError, match=message) as error:
        run(gateway, worker)

    assert type(error.value) is GatewayRunError
    assert (worker_dir / 'result.json').is_file()
    assert (gateway_dir / 'dispatch-complete').read_bytes() == b'oasis-cli-graftcode-v1\n'


def test_stale_receipt_cannot_make_a_pair_eligible(run_pair):
    from tfmutate.local_cli_process import GatewayRunError

    run, gateway_dir, worker_dir, channel, _ = run_pair
    (gateway_dir / 'dispatch-complete').write_bytes(b'oasis-cli-graftcode-v1\n')
    with pytest.raises(GatewayRunError, match='existing dispatch evidence'):
        run(_DISPATCH + "assert s.makefile('rb').readline() == b'ack\\n'\n", _START + _COMPLETE)

    assert not (worker_dir / 'started').exists()
    assert [endpoint.fileno() for endpoint in channel] == [-1, -1]


def test_partial_launch_closes_endpoints_and_reports_bounded_error(run_pair):
    from tfmutate.local_cli_process import GatewayRunError

    run, gateway_dir, worker_dir, channel, lock = run_pair
    gateway = "print(os.getpid(), flush=True)\nassert s.recv(1) == b''\n"
    bad_executable = worker_dir / 'not-the-evaluator'
    with pytest.raises(GatewayRunError, match='Could not launch the local evaluator') as error:
        run(gateway, [str(bad_executable)])

    assert type(error.value) is GatewayRunError
    assert str(bad_executable) not in str(error.value)
    assert [endpoint.fileno() for endpoint in channel] == [-1, -1]
    assert os.pread(lock.fileno(), 4, 0) == b'lock'
    gateway_pid = (gateway_dir / 'gateway.log').read_text().strip()
    assert not gateway_pid or not _live(int(gateway_pid))


def test_early_gateway_nonzero_interrupts_dormant_worker_without_dispatch(run_pair):
    from tfmutate.local_cli_process import GatewayRunError

    run, gateway_dir, worker_dir, channel, _ = run_pair
    gateway = _WAIT + "wait_for('../worker/waiting')\nsys.exit(7)\n"
    worker = '''
import signal, time
signal.alarm(4)
def cancel(signum, frame):
    pathlib.Path('cancelled').write_text(str(signum))
    raise SystemExit(17)
signal.signal(signal.SIGINT, cancel)
pathlib.Path('waiting').touch()
assert s.recv(1) == b''
time.sleep(4)
'''
    with pytest.raises(GatewayRunError, match='Gateway exited with status 7'):
        run(gateway, worker)

    assert (worker_dir / 'cancelled').read_text() == str(int(signal.SIGINT))
    assert not (worker_dir / 'started').exists()
    assert not (worker_dir / 'result.json').exists()
    assert not (gateway_dir / 'dispatch-complete').exists()
    assert [endpoint.fileno() for endpoint in channel] == [-1, -1]


def test_gateway_loss_waits_for_restoration_before_draining_engine(run_pair):
    from tfmutate.local_cli_process import GatewayRunError

    run, gateway_dir, worker_dir, _, _ = run_pair
    gateway = _WAIT + _DISPATCH + "wait_for('../worker/engine')\nsys.exit(8)\n"
    worker = _RESTORE_ON_INTERRUPT + _START + _RUN_ENGINE
    try:
        with pytest.raises(GatewayRunError, match='Gateway exited with status 8'):
            run(gateway, worker)

        assert (worker_dir / 'worker-int').read_text() == 'interrupt\n'
        assert (worker_dir / 'engine-int').is_file()
        assert (worker_dir / 'engine-term').read_text() == 'restored'
        assert not _live(int((worker_dir / 'engine').read_text()))
        assert not (gateway_dir / 'dispatch-complete').exists()
    finally:
        if (worker_dir / 'engine').is_file():
            pid = int((worker_dir / 'engine').read_text())
            if _live(pid):
                os.kill(pid, signal.SIGKILL)


def test_exited_bootstrap_does_not_allow_killing_live_evaluator(run_pair):
    from tfmutate.local_cli_process import GatewayRunError

    run, _, worker_dir, _, _ = run_pair
    gateway = _WAIT + _DISPATCH + 'time.sleep(6)\n'
    worker = _bootstrap(_RESTORE_ON_INTERRUPT + _START + _RUN_ENGINE, "wait_for('engine')\nsys.exit(9)")
    try:
        with pytest.raises(GatewayRunError, match='evaluator exited with status 9'):
            run(gateway, worker)

        assert (worker_dir / 'worker-int').read_text() == 'interrupt\n'
        assert (worker_dir / 'engine-term').read_text() == 'restored'
        assert not _live(int((worker_dir / 'started').read_text()))
    finally:
        for file in ('started', 'engine'):
            if (worker_dir / file).is_file():
                pid = int((worker_dir / file).read_text())
                if _live(pid):
                    os.kill(pid, signal.SIGKILL)


def test_unproven_marker_does_not_allow_killing_live_evaluator(run_pair, monkeypatch):
    from tfmutate import local_cli_process

    monkeypatch.setattr(local_cli_process, '_CANCEL_GRACE', 0.3)
    run, _, worker_dir, _, _ = run_pair
    gateway = _WAIT + _DISPATCH + 'time.sleep(6)\n'
    evaluator = '''
import signal, time
signal.alarm(5)
signal.signal(signal.SIGINT, lambda *_: pathlib.Path('worker-int').touch())
signal.signal(signal.SIGTERM, lambda *_: pathlib.Path('worker-term').touch())
assert s.makefile('rb').readline() == b'evaluate\\n'
pathlib.Path('started').write_text('2147483647\\n')  # Syntactic PID, never observed in this group.
pathlib.Path('actual.tmp').write_text(str(os.getpid()))
pathlib.Path('actual.tmp').rename('actual')
time.sleep(5)
'''
    worker = _bootstrap(evaluator, "wait_for('actual')\nsys.exit(9)")
    try:
        with pytest.raises(local_cli_process.CleanupUnconfirmed, match='cleanup is unconfirmed'):
            run(gateway, worker)

        assert (worker_dir / 'worker-int').exists()
        assert not (worker_dir / 'worker-term').exists()
        assert _live(int((worker_dir / 'actual').read_text()))
    finally:
        if (worker_dir / 'actual').is_file():
            pid = int((worker_dir / 'actual').read_text())
            if _live(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize('first', [signal.SIGINT, signal.SIGTERM])
def test_repeated_parent_signals_cancel_actual_evaluator_not_bootstrap(run_pair, first):
    run, _, worker_dir, _, _ = run_pair
    gateway = _WAIT + _DISPATCH + 'time.sleep(6)\n'
    worker = _bootstrap(_RESTORE_ON_INTERRUPT + _START + _RUN_ENGINE, 'sys.exit(child.wait(timeout=7))')
    finished = threading.Event()
    delivered = []
    previous_hits = []

    def previous(signum, frame):
        previous_hits.append(signum)

    def interrupt_parent():
        deadline = time.monotonic() + 5
        for sig, checkpoint in ((first, 'engine'), (signal.SIGINT, 'worker-int'), (signal.SIGTERM, 'worker-int')):
            while not (worker_dir / checkpoint).is_file():
                if finished.wait(0.005) or time.monotonic() >= deadline:
                    return
            if not finished.is_set():
                os.kill(os.getpid(), sig)
                delivered.append(sig)

    original = {sig: signal.signal(sig, previous) for sig in (signal.SIGINT, signal.SIGTERM)}
    sender = threading.Thread(target=interrupt_parent)
    sender.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            run(gateway, worker)

        assert signal.getsignal(signal.SIGINT) is signal.getsignal(signal.SIGTERM) is previous
        assert delivered == [first, signal.SIGINT, signal.SIGTERM]
        assert not previous_hits
        assert not (worker_dir / 'bootstrap-int').exists()
        assert (worker_dir / 'worker-int').read_text() == 'interrupt\n'
        assert (worker_dir / 'engine-int').is_file()
        assert (worker_dir / 'engine-term').read_text() == 'restored'
        assert not _live(int((worker_dir / 'engine').read_text()))
    finally:
        finished.set()
        sender.join(timeout=1)
        for sig, handler in original.items():
            signal.signal(sig, handler)
