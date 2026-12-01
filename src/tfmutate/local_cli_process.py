"""Private process boundary for the mandatory local Gateway dispatch."""
from __future__ import annotations

import errno
import math
import os
import re
import signal
import socket
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType


_STARTUP_TIMEOUT = 20.0
_ENGINE_GRACE = 3.0
_CANCEL_GRACE = 10.0
_TERM_GRACE = 1.0
_KILL_GRACE = 2.0
_POLL_INTERVAL = 0.02
_PROBE_TIMEOUT = 2.0
_RECEIPT = b'oasis-cli-graftcode-v1\n'


class GatewayRunError(RuntimeError):
    """The local Gateway/evaluator pair did not produce an eligible result."""


class CleanupUnconfirmed(GatewayRunError):
    """The caller must retain diagnostic state; process cleanup is not proven."""


@contextmanager
def _latched_interrupts() -> Iterator[Callable[[], bool]]:
    interrupted = False

    def latch(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = True

    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handler = signal.getsignal(signum)
            if handler is None:
                raise GatewayRunError('Could not preserve the local CLI interrupt handler.')
            try:
                signal.signal(signum, latch)
                previous[signum] = handler
            except ValueError:
                raise GatewayRunError('Local Gateway supervision requires the main thread.') from None
        yield lambda: interrupted
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def _gateway_log(directory: Path) -> Iterator[int]:
    try:
        fd = os.open(directory / 'gateway.log', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        raise GatewayRunError('Could not create private gateway.log.') from None
    try:
        yield fd
    finally:
        os.close(fd)


def _launch(command: list[str], directory: Path, env: dict[str, str], fds: tuple[int, ...],
            stdout: int, role: str) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            command, cwd=directory, env=env, pass_fds=fds, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT,
        )
    except (OSError, ValueError):
        raise GatewayRunError(f'Could not launch the local {role}; check its executable and platform.') from None


def _require_fresh(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise GatewayRunError('Could not inspect private dispatch directory.') from None
    raise GatewayRunError('Local run directory contains existing dispatch evidence.')


def _marker(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('not a regular file')
        return os.read(fd, limit + 1)
    finally:
        os.close(fd)


def _started_pid(path: Path) -> int | None:
    try:
        marker = _marker(path, 11)
        # An evaluator may use an ordinary write rather than an atomic rename.
        if marker is None or re.fullmatch(rb'[0-9]{0,10}', marker):
            return None
        if not re.fullmatch(rb'[1-9][0-9]{0,9}\n', marker):
            raise ValueError
        pid = int(marker)
        if not 1 < pid <= 2**31 - 1:
            raise ValueError
        return pid
    except (ValueError, OSError):
        raise GatewayRunError('Invalid local evaluator startup marker.') from None


@dataclass
class _Evaluator:
    process: subprocess.Popen[bytes]
    marker: Path
    started: int | None = None
    owns_started: bool = False

    def read_start(self) -> int | None:
        if self.started is not None:
            return self.started
        pid = _started_pid(self.marker)
        if pid is None:
            return None
        group = self.process.pid
        if pid == group:
            self.owns_started = True
        else:
            try:
                if os.getpgid(pid) != group or os.getsid(pid) != group:
                    raise GatewayRunError('Local evaluator startup PID is not in its isolated group.')
                self.owns_started = True
            except ProcessLookupError:
                # A fast onefile evaluator may have exited. The marker still
                # gates dispatch, but cannot identify which process may restore.
                pass
            except OSError:
                raise GatewayRunError('Could not verify the local evaluator startup PID.') from None
        self.started = pid
        return pid

    def known_start(self) -> int | None:
        try:
            pid = self.read_start()
        except GatewayRunError:
            return None  # Invalid evidence is not permission to kill anything.
        return pid if self.owns_started else None


def _monitor(gateway: subprocess.Popen[bytes], worker: _Evaluator, receipt_path: Path,
             deadline: float, budget: float, interrupted: Callable[[], bool]) -> None:
    dispatched = receipt_validated = worker_exit_checked = False
    while not interrupted():
        gateway_code, worker_code = gateway.poll(), worker.process.poll()
        if gateway_code not in (None, 0):
            raise GatewayRunError(f'Local Gateway exited with status {gateway_code}; check its CPython runtime.')
        if worker_code not in (None, 0):
            raise GatewayRunError(f'Local evaluator exited with status {worker_code}.')
        now = time.monotonic()
        if not dispatched:
            if now >= deadline:
                raise GatewayRunError(f'Local Gateway dispatch timed out after {_STARTUP_TIMEOUT:g}s; '
                                      'check its executable and CPython runtime.')
            if worker.read_start() is not None:
                dispatched = True
                deadline = now + budget + _ENGINE_GRACE
            elif worker_code == 0:
                raise GatewayRunError('Local evaluator exited without a startup marker.')
        elif now >= deadline:
            raise GatewayRunError(f'Local evaluation timed out (budget {budget:g}s plus {_ENGINE_GRACE:g}s grace).')
        if worker_code == 0 and not worker_exit_checked:
            if worker.started != worker.process.pid:
                try:
                    members = _group_members(worker.process.pid)
                except CleanupUnconfirmed:
                    raise GatewayRunError('Could not verify the local evaluator bootstrap exit.') from None
                if members and (not worker.owns_started or worker.started in members):
                    raise GatewayRunError('Local evaluator bootstrap exited before its evaluator.')
            worker_exit_checked = True
        if gateway_code == 0 and not receipt_validated:
            try:
                receipt = _marker(receipt_path, len(_RECEIPT))
            except OSError:
                receipt = None
            if receipt != _RECEIPT:
                raise GatewayRunError('Local Gateway exited without a valid dispatch receipt; check its runtime.')
            receipt_validated = True
        if gateway_code == worker_code == 0:
            return
        time.sleep(_POLL_INTERVAL)


def _group_members(group: int) -> set[int]:
    try:
        probe = subprocess.run(
            ['/bin/ps', '-axo', 'pid=,pgid=,stat='],
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
            env={'LC_ALL': 'C'}, check=True, timeout=_PROBE_TIMEOUT,
        )
        rows = [(int(pid), int(pgid), status) for pid, pgid, status in
                (line.split() for line in probe.stdout.splitlines())]
        if (os.getpid(), os.getpgrp()) not in {(pid, pgid) for pid, pgid, _ in rows}:
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise CleanupUnconfirmed('Could not inspect local process groups; cleanup is unconfirmed.') from None
    # Zombies cannot execute or write. Orphaned ones can only be reaped by
    # their new parent, so they do not block verification of a stopped group.
    return {pid for pid, pgid, status in rows if pgid == group and not status.startswith(b'Z')}


def _signal_group(group: int, signum: signal.Signals) -> None:
    try:
        os.killpg(group, signum)
    except ProcessLookupError:
        pass
    except OSError as exc:
        # Darwin can return EPERM if all members exited before this call.
        # Never treat an actual denial on a live or uninspectable group as clean.
        if exc.errno == errno.EPERM and not _group_members(group):
            return
        raise CleanupUnconfirmed('Could not signal a local process group; cleanup is unconfirmed.') from None


def _signal_member(pid: int, group: int, signum: signal.Signals) -> None:
    try:
        # Recheck a saved ps row: do not signal a PID that has left the session or group.
        if os.getsid(pid) == group and os.getpgid(pid) == group:
            os.kill(pid, signum)
    except ProcessLookupError:
        pass
    except OSError:
        raise CleanupUnconfirmed('Could not signal a local process-group member; cleanup is unconfirmed.') from None


def _drain_group(group: int, role: str, members: set[int] | None = None) -> None:
    if members is None:
        members = _group_members(group)
    for signum, grace in ((signal.SIGTERM, _TERM_GRACE), (signal.SIGKILL, _KILL_GRACE)):
        deadline = time.monotonic() + grace
        signalled: set[int] = set()
        while members:
            for pid in members - signalled:
                _signal_member(pid, group, signum)
                signalled.add(pid)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_POLL_INTERVAL, remaining))
            members = _group_members(group)
        else:
            return
    if _group_members(group):
        raise CleanupUnconfirmed(f'Local {role} process group did not stop; cleanup is unconfirmed.')


def _stop_gateway(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        _signal_group(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=_TERM_GRACE)
        except subprocess.TimeoutExpired:
            _signal_group(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=_KILL_GRACE)
            except subprocess.TimeoutExpired:
                raise CleanupUnconfirmed('Local Gateway did not stop; cleanup is unconfirmed.') from None


def _interrupt_evaluator(worker: _Evaluator) -> None:
    group = worker.process.pid
    pid = worker.known_start()
    if pid == group:
        if worker.process.poll() is None:
            _signal_group(group, signal.SIGINT)
        return
    try:
        members = _group_members(group)
    except CleanupUnconfirmed:
        # Attempt cancellation even if we cannot enumerate engines. A
        # fresh inspection is still required before we confirm cleanup.
        if pid is not None:
            _signal_member(pid, group, signal.SIGINT)
        elif worker.process.poll() is None:
            _signal_group(group, signal.SIGINT)
        return
    if pid is None:
        pid = worker.known_start()  # The marker could appear during ps.
    if pid is not None and pid != group:
        _signal_member(pid, group, signal.SIGINT)
        members = members - {group, pid}  # Do not interrupt the onefile bootstrap.
    elif pid is None and members - {group}:
        # Before the marker, a nonleader may be a dormant onefile evaluator.
        members = members - {group}
    for member in members:
        _signal_member(member, group, signal.SIGINT)


def _finish_evaluator(worker: _Evaluator, deadline: float) -> None:
    process = worker.process
    group = process.pid
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        # A bootstrap that outlives a proven-stopped evaluator can be drained;
        # never escalate if the evaluator may still be restoring.
        pid = worker.known_start()
        if pid is not None and pid != group:
            members = _group_members(group)
            if pid not in members:
                _drain_group(group, 'evaluator', members)
                process.poll()
                return
        raise CleanupUnconfirmed('Local evaluator may still be restoring; cleanup is unconfirmed.') from None

    while True:
        # Read the marker BEFORE taking the snapshot used to prove exit.
        pid = worker.known_start()
        members = _group_members(group)
        if not members or (pid is not None and pid not in members):
            _drain_group(group, 'evaluator', members)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CleanupUnconfirmed('Local evaluator may still be restoring; cleanup is unconfirmed.')
        time.sleep(min(_POLL_INTERVAL, remaining))


def _finish(gateway: subprocess.Popen[bytes] | None, worker: _Evaluator | None, *, cancel: bool) -> None:
    deadline = time.monotonic() + _CANCEL_GRACE
    try:
        try:
            if cancel and worker is not None:
                _interrupt_evaluator(worker)
        finally:
            if gateway is not None:
                if cancel:
                    _stop_gateway(gateway)
                _drain_group(gateway.pid, 'Gateway')
    finally:
        if worker is not None:
            _finish_evaluator(worker, deadline)


def supervise(gateway_command: list[str], worker_command: list[str], *, gateway_dir: Path,
              worker_dir: Path, gateway_env: dict[str, str], worker_env: dict[str, str],
              channel: tuple[socket.socket, socket.socket], locks: tuple[int, ...], budget: float,
              interrupted: Callable[[], bool]) -> None:
    """Run and reap the isolated pair on the main thread; take socket ownership.

    The caller holds both locks and latches signals through source verification
    and publication; this function only supervises the two child processes.
    CleanupUnconfirmed supersedes normal failures and interrupts if the caller
    must retain diagnostic state. Descendants leaving their group are unsupported.
    """
    with channel[0], channel[1]:
        gateway = worker = None
        eligible = False
        failure = None
        try:
            deadline = time.monotonic() + _STARTUP_TIMEOUT
            receipt, started = gateway_dir / 'dispatch-complete', worker_dir / 'started'
            try:
                if not math.isfinite(budget) or budget <= 0:
                    raise GatewayRunError('Local evaluation budget must be finite and positive.')
                _require_fresh(receipt)
                _require_fresh(started)
                with _gateway_log(gateway_dir) as log:
                    if not interrupted():
                        gateway = _launch(gateway_command, gateway_dir, gateway_env, (channel[0].fileno(),),
                                          log, 'Gateway')
                    if not interrupted():
                        process = _launch(worker_command, worker_dir, worker_env, (channel[1].fileno(), *locks),
                                          subprocess.DEVNULL, 'evaluator')
                        worker = _Evaluator(process, started)
            finally:
                channel[0].close()
                channel[1].close()
            if gateway is not None and worker is not None:
                _monitor(gateway, worker, receipt, deadline, budget, interrupted)
                eligible = not interrupted()
        except GatewayRunError as exc:
            failure = exc
        finally:
            _finish(gateway, worker, cancel=not eligible or interrupted())
        # An unresolved cleanup takes priority over an ordinary interrupt so
        # the caller knows to retain private diagnostic state.
        if interrupted():
            raise KeyboardInterrupt
        if failure is not None:
            raise failure
