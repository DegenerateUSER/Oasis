"""Child-only runner integration. Native engine output remains private local evidence."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .. import orchestrator, runner
from ..hosted_progress import HostedProgress
from ..mutators import CATALOG
from ..parser import find_test_module_dirs
from .jobs import execution_lock
from .store import private_dir, read_bytes, safe_path, write_json
from .validation import test_command, validate_job


def _group_members() -> set[int]:
    """Live members of this dedicated POSIX worker group, not full ancestry.

    The worker stays group leader until ownership is released. Never run this
    from a signal handler, and exclude both the worker and our temporary ps.
    Trusted code that escapes with setsid/setpgid is outside this boundary.
    """
    owner = os.getpid()
    if os.getpgrp() != owner:
        raise RuntimeError('worker is not the leader of its isolated process group')
    # Keep the bounded diagnostic outside the group that receives cancellation.
    with subprocess.Popen(['/bin/ps', '-axo', 'pid=,pgid=,stat='],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as probe:
        try:
            output, error = probe.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            probe.kill()  # Only our ps probe, never the restoration worker.
            probe.communicate()
            raise RuntimeError('process-group inspection timed out') from None
        if probe.returncode:
            raise RuntimeError(f'process-group inspection failed: {error.strip()}')
        members = set()
        owner_visible = False
        for line in output.splitlines():
            fields = line.split()
            if len(fields) != 3:
                raise RuntimeError('invalid process-group inspection output')
            pid, group = map(int, fields[:2])
            if pid == owner:
                if owner_visible or group != owner or fields[2].startswith('Z'):
                    raise RuntimeError('invalid worker row in process-group inspection')
                owner_visible = True
                continue
            if group != owner or pid == probe.pid:
                continue
            # Reap direct children left by interrupted subprocess.run calls.
            # Orphan zombies cannot execute or write source and may be reaped
            # only by their new parent; do not wait forever for those.
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if not fields[2].startswith('Z'):
                members.add(pid)
        if not owner_visible:
            raise RuntimeError('process-group inspection cannot see its worker')
    return members


def _drain_descendants() -> bool:
    """After restoration, TERM then bounded KILL of same-group members only.

    Return whether there were live descendants. Failure is not permission to
    release execution.lock: the caller retains ownership and retries instead.
    """
    owner = os.getpid()
    seen = False
    terminated = set()
    for escalation, seconds in ((False, 1.0), (True, 2.0)):
        deadline = time.monotonic() + seconds
        killed = set()
        while True:
            members = _group_members()
            if not members:
                return seen
            seen = True
            for pid in members:
                if pid == owner:
                    raise RuntimeError('refusing to signal the restoration worker')
                signum = signal.SIGTERM if pid not in terminated else signal.SIGKILL
                if pid in terminated and (not escalation or pid in killed):
                    continue
                try:
                    # Recheck membership immediately before signalling a PID.
                    if os.getpgid(pid) != owner:
                        continue
                    os.kill(pid, signum)
                except ProcessLookupError:
                    continue
                if signum == signal.SIGTERM:
                    terminated.add(pid)
                else:
                    killed.add(pid)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
    raise RuntimeError('same-group descendants have not stopped after TERM/KILL; execution ownership retained')


def run(directory: Path) -> None:
    directory = safe_path(directory)
    root = directory.parent.parent
    lock = execution_lock(root)
    budget_expired = False
    cancel_requested = False
    in_child_command = False
    config = None
    hosted = None
    finish = None
    workspace = None
    hosted_progress = None

    def interrupted(signum, frame):
        nonlocal cancel_requested
        if cancel_requested:
            return
        cancel_requested = True
        signal.setitimer(signal.ITIMER_REAL, 0)
        # A first interrupt is unsafe inside source/lock-file restoration as
        # well as a second one. Raise only inside a known subprocess boundary;
        # elsewhere latch the signal and let the next checkpoint stop the run.
        if in_child_command:
            raise KeyboardInterrupt

    def deadline(signum, frame):
        nonlocal budget_expired
        if not cancel_requested:
            budget_expired = True
            os.killpg(os.getpgrp(), signal.SIGINT)

    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGALRM, deadline)
    progress = {'phase': 'checking', 'completed_commands': 0}
    write_json(directory / 'progress.json', progress)
    original = runner.Runner._exec
    run_command = subprocess.run

    def cancellable_command(*args, **kwargs):
        nonlocal in_child_command
        try:
            in_child_command = True
            if cancel_requested:
                raise KeyboardInterrupt
            return run_command(*args, **kwargs)
        finally:
            in_child_command = False

    def tracked(self, argv, timeout):
        phase = argv[1] if len(argv) > 1 else 'command'
        if hosted_progress is None:
            progress['phase'] = phase
            write_json(directory / 'progress.json', progress)
        result = original(self, argv, timeout)
        if hosted_progress is None:
            progress['completed_commands'] += 1
            write_json(directory / 'progress.json', progress)
            print(f"Completed command {progress['completed_commands']}: {phase}", flush=True)
        else:
            hosted_progress.command_finished()
        return result

    def check_active() -> float:
        nonlocal budget_expired
        if cancel_requested:
            raise KeyboardInterrupt
        assert finish is not None
        remaining = finish - time.monotonic()
        if remaining <= 0:
            budget_expired = True
            raise KeyboardInterrupt
        return remaining

    def checkpoint(event: dict) -> None:
        check_active()
        assert hosted_progress is not None
        hosted_progress.update(event)

    def cleanup_phase(phase: str) -> None:
        if hosted_progress is not None:
            hosted_progress.update({'phase': phase})
        else:
            progress['phase'] = phase
            write_json(directory / 'progress.json', progress)

    result = {'state': 'failed', 'error': 'Worker did not finish'}
    fault_code = 'job_failed'
    try:
        # Scoped to this dedicated worker process. This also covers subprocess
        # calls outside Runner._exec (e.g. validation Git and the syntax gate).
        subprocess.run = cancellable_command
        runner.Runner._exec = tracked
        request = json.loads(read_bytes(directory / 'request.json', 64 * 1024))
        hosted = request.get('hosted')
        budget = min(14_400 if hosted is not None else 7200, max(1, request['budget_seconds']))
        finish = time.monotonic() + budget
        signal.setitimer(signal.ITIMER_REAL, budget)
        write_json(directory / 'ready.json', {'ready': True})
        if hosted is not None:
            candidate = safe_path(Path(hosted['workspace']))
            if (not re.fullmatch(r'job-[a-f0-9]{32}', candidate.name)
                    or os.environ.get('HOME') != str(candidate / 'home')):
                raise ValueError('invalid private workspace')
            workspace = candidate
            hosted_progress = HostedProgress(lambda event: write_json(directory / 'progress.json', event))
        if (directory / 'cancel.json').is_file():
            raise KeyboardInterrupt
        if hosted_progress is None:
            config = validate_job(request, root)
            options = {}
        else:
            from ..hosted_profiles import parse_profile, stage_profile
            assert hosted is not None and finish is not None
            fault_code = 'source_unavailable'
            profile = parse_profile(hosted['preset'], hosted['profile'])
            if profile.budget_seconds != budget or workspace is None:
                raise ValueError('inconsistent hosted request')
            checkpoint({'phase': 'preparing_source'})
            target = stage_profile(profile, Path(hosted['bundle_dir']), workspace, os.environ,
                                   remaining_seconds=check_active)
            checkpoint({'phase': 'checking'})
            config = validate_job({
                'target_path': str(target), 'engine': profile.engine, 'operators': list(profile.operators),
                'test_directory': profile.test_directory, 'acknowledge_execution': True,
                'max_mutants': profile.max_mutants, 'timeout': profile.timeout_seconds,
                'init_timeout': profile.init_timeout_seconds, 'init_attempts': 1,
            }, root, env=os.environ)
            if len(find_test_module_dirs(target, profile.test_directory)) > 32:
                raise ValueError('hosted source exceeds the module limit')
            budget = check_active()
            fault_code = 'job_failed'
            options = {'progress': checkpoint, 'bounded_discovery': True}
        artifacts = private_dir(directory / 'artifacts')
        outcome = orchestrator.run_repo(Path(config['target_path']), artifacts,
            test_cmd=test_command(config), operators=[CATALOG[op] for op in config['operators']],
            timeout=config['timeout'], init_timeout=config['init_timeout'], init_attempts=config['init_attempts'],
            budget_seconds=budget if hosted is not None else config['budget_seconds'],
            max_mutants=config['max_mutants'], output_csv=artifacts / 'results.csv', **options)
        if hosted_progress is not None:
            checkpoint({'phase': 'finalizing'})
        result = {'state': 'completed' if outcome.status in {'completed', 'skipped'} else 'failed',
                  'error': outcome.reason[:4000] or None, 'outcome': asdict(outcome)}
    except KeyboardInterrupt:
        cancel_requested = True
        result = {'state': 'cancelled', 'error': None}
    except Exception as exc:
        result = {'state': 'failed', 'error': f'{type(exc).__name__}: {exc}'[:4000]}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        subprocess.run = run_command
        runner.Runner._exec = original
        # Core restoration finally blocks have finished before TERM/KILL can
        # reach any descendants. Keep this worker, its group ID and its flock
        # alive until draining is confirmed, even if the GUI server restarts.
        try:
            cleanup_phase('draining')
        except OSError:
            pass  # A progress-write failure must not bypass descendant draining.
        cleanup_failed = False
        while True:
            try:
                drained = _drain_descendants()
                break
            except Exception as exc:
                cleanup_failed = True
                result = {'state': 'failed', 'error': f'Descendant cleanup failed before retry: {exc}'[:4000]}
                progress.update(phase='cleanup_blocked', error=result['error'] + '; execution ownership retained until cleanup is confirmed')
                try:
                    cleanup_phase('cleanup_blocked')
                except OSError:
                    pass  # Inspection failure must not make us drop the flock.
                time.sleep(0.5)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        cancel_requested = cancel_requested or (directory / 'cancel.json').is_file()
        if cancel_requested and result['state'] in {'completed', 'cancelled'}:
            result = {'state': 'failed' if budget_expired else 'cancelled',
                      'error': 'Wall-clock execution budget exhausted; owned source restoration finished.' if budget_expired else None}
        # A descendant's shutdown handler may itself have written source after
        # restoration. Confirm tracked/index cleanliness only once it is stopped.
        if config and (hosted is not None or cancel_requested or drained or cleanup_failed):
            from .validation import _git
            try:
                repo = Path(_git(Path(config['target_path']), 'rev-parse', '--show-toplevel'))
                if _git(repo, 'status', '--porcelain', '--untracked-files=no'):
                    raise ValueError('tracked changes remain after cleanup; inspect the repository before rerunning')
            except Exception as exc:
                cleanup_failed = True
                result = {'state': 'failed', 'error': f'Restoration could not be confirmed: {exc}'}
        if workspace is not None:
            try:
                shutil.rmtree(workspace)
            except OSError:
                cleanup_failed = True
                result = {'state': 'failed', 'error': 'Disposable hosted source could not be removed'}
        if hosted is not None:
            if budget_expired and not cleanup_failed:
                result = {'state': 'failed', 'error': 'Hosted wall-clock budget exhausted',
                          'fault_code': 'budget_exhausted'}
            elif cancel_requested and not cleanup_failed and fault_code == 'source_unavailable':
                # A same-group Git process can exit on SIGINT before staging
                # returns, surfacing as a source error. It is a cancellation
                # only after descendants and the disposable checkout are gone.
                result = {'state': 'cancelled', 'error': None}
            elif result['state'] == 'failed':
                result['fault_code'] = 'cleanup_failed' if cleanup_failed else fault_code
            try:
                cleanup_phase(result['state'])
            except OSError:
                pass  # Still persist the terminal result after cleanup.
        write_json(directory / 'result.json', result)
        lock.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    run(Path(sys.argv[1]))
