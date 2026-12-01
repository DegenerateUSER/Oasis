"""Private, mandatory Graftcode dispatch for the trusted local CLI only."""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import platform
import shutil
import signal
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from . import state
from .gui.store import read_bytes, write_json
from .local_cli_process import (
    CleanupUnconfirmed,
    GatewayRunError,
    supervise,
)
from .provenance import can_resume

if TYPE_CHECKING:
    from .orchestrator import RepoResult

_PROTOCOL = 'oasis-cli-graftcode-v1'
_GATEWAY_VERSION = '1.5.2'
_GATEWAY_BUILD = (133_976_992, '739598ea2f00326b4f3420ee8e4ea003a1512d9cf41bb122a57495357ed55237')
_GATEWAY_HELP = (f'Set OASIS_GRAFTCODE_GATEWAY to the verified Graftcode Gateway {_GATEWAY_VERSION} '
                 'macOS arm64 gg (see Docs/GRAFTCODE.md).')
_PYTHON_HELP = 'Set OASIS_GRAFTCODE_PYTHON to an absolute path to arm64 CPython with a shared libpython (see Docs/GRAFTCODE.md).'
_NETWORK_DENIED = '(version 1) (allow default) (deny network*)'

# This fixed stdlib-only module is also available from the Nuitka binary. It
# never receives the source path, engine parameters or the caller's environment.
_RECEIVER = '''import os
from pathlib import Path
import socket

class OasisCli:
    @staticmethod
    def evaluate() -> int:
        with socket.socket(fileno=int(os.environ['OASIS_CLI_DISPATCH_FD'])) as peer:
            peer.sendall(b'E')
            if peer.recv(1) != b'R':
                raise RuntimeError('local evaluator did not acknowledge dispatch')
        with Path('dispatch-complete').open('xb') as receipt:
            receipt.write(b'oasis-cli-graftcode-v1\\n')
        return 0
'''
_RUNTIME_INFO = (
    'import json, platform, sys, sysconfig; '
    'print(json.dumps([sys.implementation.name, platform.machine(), sys.base_prefix, '
    'sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LDLIBRARY")]))'
)
_WORKER_BOOT = (
    'import sys; sys.path.insert(0, sys.argv.pop(1)); '
    'from tfmutate.local_cli_gateway import run_worker; raise SystemExit(run_worker(sys.argv[1:]))'
)


def _gateway_path() -> Path:
    if 'OASIS_GRAFTCODE_GATEWAY' in os.environ:
        candidate = os.environ['OASIS_GRAFTCODE_GATEWAY']
    else:
        absolute_path = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute())
        candidate = shutil.which('gg', path=absolute_path) or ''
    source = Path(candidate).expanduser()
    if not source.is_absolute() or not source.is_file() or not os.access(source, os.X_OK):
        raise GatewayRunError(f'Graftcode Gateway is unavailable; no evaluation started. {_GATEWAY_HELP}')
    return source.resolve(strict=True)


def _private_gateway(source: Path, folder: Path) -> tuple[Path, str]:
    """Verify the executable copy we actually run, not a mutable PATH entry."""
    size, expected = _GATEWAY_BUILD
    target = folder / 'gg'
    digest = hashlib.sha256()
    with source.open('rb') as before, target.open('xb') as after:
        if os.fstat(before.fileno()).st_size != size:
            raise GatewayRunError(f'Unsupported or modified Graftcode Gateway. {_GATEWAY_HELP}')
        for chunk in iter(lambda: before.read(1024 * 1024), b''):
            digest.update(chunk)
            after.write(chunk)
            if after.tell() > size:
                raise GatewayRunError(f'Graftcode executable changed while preparing it. {_GATEWAY_HELP}')
        if after.tell() != size or digest.hexdigest() != expected:
            raise GatewayRunError(f'Unsupported or modified Graftcode Gateway. {_GATEWAY_HELP}')
    target.chmod(0o700)
    return target, expected


def _runtime(env: dict[str, str]) -> tuple[str, str]:
    configured = os.environ.get('OASIS_GRAFTCODE_PYTHON')
    if configured is None and '__compiled__' not in globals():
        info = (sys.implementation.name, platform.machine(), sys.base_prefix,
                sysconfig.get_config_var('LIBDIR'), sysconfig.get_config_var('LDLIBRARY'))
    else:
        python = Path(configured or '').expanduser()
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            raise GatewayRunError(f'Graftcode could not find an external CPython runtime. {_PYTHON_HELP}')
        try:
            result = subprocess.run([str(python), '-I', '-S', '-c', _RUNTIME_INFO], timeout=5, check=True,
                                    env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            info = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise GatewayRunError(f'Graftcode could not inspect CPython. {_PYTHON_HELP}') from exc
    try:
        implementation, machine, prefix, libdir, library = info
        dylib = Path(libdir) / library
        if (implementation == 'cpython' and machine == 'arm64' and Path(prefix).is_absolute()
                and Path(prefix).is_dir() and dylib.is_absolute() and dylib.is_file()):
            return str(Path(prefix).resolve()), str(dylib.resolve())
    except (TypeError, ValueError):
        pass
    raise GatewayRunError(f'Graftcode requires an arm64 CPython shared library. {_PYTHON_HELP}')


@contextmanager
def _lock(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'r+b') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise GatewayRunError(f'Unsafe local Oasis lock: {path}')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise GatewayRunError(f'Another local Oasis evaluation owns {path}; wait for cleanup.') from exc
        yield stream


def _mark(stream, value: bytes) -> None:
    stream.seek(0)
    stream.write(value)
    stream.truncate()
    stream.flush()
    os.fsync(stream.fileno())


def _confirm_source(repo: Path, owner) -> None:
    # Terminal SIGINT also targets the foreground process group. Verify in a
    # short-lived separate session so repeat Ctrl+C cannot interrupt Git here.
    try:
        result = subprocess.run(['git', '-C', str(repo), 'status', '--porcelain', '--untracked-files=no'],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30, start_new_session=True)
        if result.returncode or result.stdout.strip():
            raise CleanupUnconfirmed(f'Source restoration could not be confirmed at {repo}.')
        _mark(owner, b'')
    except (OSError, subprocess.SubprocessError) as exc:
        raise CleanupUnconfirmed(f'Source restoration could not be confirmed at {repo}: {exc}') from exc


def _discard_temporary(*directories: Path | None) -> None:
    """After proven source/process cleanup, discard temp data without changing the outcome."""
    for path in directories:
        if path is None:
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            # A failed buffered write could be retried at interpreter shutdown.
            with suppress(AttributeError, OSError, ValueError):
                warning = f'warning: could not remove private directory {path}: {exc}\n'
                os.write(sys.stderr.fileno(), warning.encode('utf-8', 'backslashreplace'))


def _artifacts(csv: Path) -> tuple[Path, Path, Path, Path]:
    return csv.with_suffix('.raw'), csv, csv.with_suffix('.summary.json'), csv.with_suffix('.manifest.json')


def _verify(csv: Path, gateway_sha256: str) -> None:
    raw, _, summary, manifest = _artifacts(csv)
    try:
        value = json.loads(read_bytes(manifest, 64 * 1024 * 1024))
        execution = value['configuration']['options']['local_graftcode']
        entries = list(raw.rglob('*'))
        paths = [csv, summary, *(p for p in entries if not p.is_dir())]
        if (not raw.is_dir() or raw.is_symlink()
                or any(p.is_symlink() for p in entries)
                or any(p.is_symlink() or not p.is_file() for p in paths)
                or execution != {'protocol': _PROTOCOL, 'gateway_sha256': gateway_sha256}
                or set(value['artifacts_sha256']) != {str(p.relative_to(csv.parent)) for p in paths}
                or not can_resume(manifest, csv, value['signature'], require_resumable=False,
                                  verify_configuration=True)):
            raise ValueError('manifest did not match all result bytes')
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise GatewayRunError('Graftcode evaluation artifacts did not verify; no successful result.') from exc


def _publish(staged: Path, output: Path, interrupted: Callable[[], bool]) -> None:
    """Publish without clobber, and roll back owned paths if the commit fails."""
    source, destination = _artifacts(staged), _artifacts(output)
    if any(os.path.lexists(path) for path in destination):
        raise GatewayRunError('Output appeared during evaluation; no result published. Choose a new --output.')
    created: list[tuple[Path, os.stat_result]] = []

    def mkdir(path: Path) -> None:
        path.mkdir(mode=0o700)
        created.append((path, path.lstat()))

    def link(before: Path, after: Path) -> None:
        info = before.lstat()
        os.link(before, after, follow_symlinks=False)
        created.append((after, info))

    try:
        if interrupted():
            raise KeyboardInterrupt
        mkdir(destination[0])
        for path in sorted(source[0].rglob('*')):
            if interrupted():
                raise KeyboardInterrupt
            target = destination[0] / path.relative_to(source[0])
            if path.is_dir():
                mkdir(target)
            else:
                link(path, target)
        for before, after in zip(source[1:], destination[1:]):
            if interrupted():
                raise KeyboardInterrupt
            link(before, after)  # Linking the manifest last commits the result.
    except BaseException as exc:
        blocked = []
        for path, info in reversed(created):
            try:
                if not os.path.samestat(path.lstat(), info):
                    continue  # Not ours anymore.
                if stat.S_ISDIR(info.st_mode):
                    path.rmdir()  # Never delete another writer's contents.
                else:
                    path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                blocked.append(path)
        if blocked:
            raise GatewayRunError(f'Result not published and rollback could not remove {blocked[0]}. '
                                  'Inspect those paths or choose a new --output.') from exc
        raise


def _worker_argv(folder: Path, fd: int) -> list[str]:
    if '__compiled__' in globals():
        # Nuitka onefile may expose an extracted, nonexistent `python` in
        # sys.executable. Launch the original package as a new invocation.
        original = getattr(globals()['__compiled__'], 'original_argv0', None) or sys.argv[0]
        binary = shutil.which(original)
        if binary is None:
            raise GatewayRunError('Cannot locate the original Oasis executable for the local evaluator.')
        return [str(Path(binary).resolve(strict=True)), '--_oasis-cli-worker', str(folder), str(fd)]
    return [sys.executable, '-I', '-c', _WORKER_BOOT, str(Path(__file__).resolve().parents[1]), str(folder), str(fd)]


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    if '__compiled__' in globals():
        # Let the new onefile bootstrap create its own unpacked runtime.
        env = {name: value for name, value in env.items()
               if not name.startswith('NUITKA_ONEFILE_') and name != 'NUITKA_ORIGINAL_ARGV0'}
    return env


def _gateway_argv(gg: Path) -> list[str]:
    return ['/usr/bin/sandbox-exec', '-p', _NETWORK_DENIED, str(gg), '--runtime', 'python',
            '--modules', 'module/oasis_cli_receiver.py', '--GSMU=0', '--GMA=0', '--GV=0', '--graftOnly',
            '--noVersioning', '--types', 'oasis_cli_receiver.OasisCli', '--methods', 'evaluate',
            '--initMethod', 'oasis_cli_receiver.OasisCli.evaluate']


def _gateway_diagnostic(folder: Path) -> str:
    try:
        tail = read_bytes(folder / 'gateway.log', 2048, tail=True).decode('utf-8', errors='replace')
    except (OSError, ValueError):
        return ''
    if not tail.strip():
        return ''
    # The Gateway receives a scrubbed environment, not the local request.
    return '\nGateway diagnostic (last lines):\n' + '\n'.join(tail.splitlines()[-8:])


def evaluate(root: Path, output: Path, options: dict, *, interrupted: Callable[[], bool]) -> tuple[RepoResult, dict]:
    """Run only after a real receiver call; withhold publication until both children settle."""
    from .metrics import summarize
    from .orchestrator import RepoResult
    from .reporter import read_csv

    source = _gateway_path()
    if sys.platform != 'darwin' or platform.machine() != 'arm64' or not os.access('/usr/bin/sandbox-exec', os.X_OK):
        raise GatewayRunError('This local Graftcode release requires native macOS arm64 and sandbox-exec. '
                              'No evaluation started; help, preview and Signal are unchanged.')
    budget = options['budget_seconds']
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError('--budget-seconds must be finite and positive')
    output = output.parent.resolve() / output.name
    destinations = _artifacts(output)
    if len(set(destinations)) != len(destinations) or any(p.is_symlink() for p in destinations):
        raise ValueError('--output must name distinct, non-symlink result paths')
    repo = state.repo_root_of(root).resolve()
    git_dir = state._git(repo, 'rev-parse', '--absolute-git-dir')
    if git_dir.returncode or not git_dir.stdout.strip():
        raise GatewayRunError('Could not locate the Git worktree lock; no evaluation started.')
    source_lock = Path(git_dir.stdout.strip()).resolve(strict=True) / 'oasis-cli.lock'
    output.parent.mkdir(parents=True, exist_ok=True)
    with _lock(source_lock) as owner, _lock(output.parent / '.oasis-cli.lock') as publisher:
        if os.fstat(owner.fileno()).st_size:
            raise CleanupUnconfirmed(f'An earlier Graftcode run did not confirm cleanup. Inspect its processes and '
                                     f'the source, then clear {source_lock} before rerunning.')
        state.require_clean(repo)
        run = Path(tempfile.mkdtemp(prefix='oasis-local-graftcode-')).resolve()
        stage = None
        keep = False
        try:
            gg_dir, control = run / 'gateway', run / 'worker'
            for folder in (gg_dir / 'home', gg_dir / 'tmp', gg_dir / 'module', control):
                folder.mkdir(parents=True, mode=0o700)
            env = {'PATH': '/usr/bin:/bin', 'HOME': str(gg_dir / 'home'), 'TMPDIR': str(gg_dir / 'tmp'),
                   'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
            env['PYTHONHOME'], env['HYPERTUBE_PYTHON_RUNTIME_PATH'] = _runtime(env)
            gg, digest = _private_gateway(source, gg_dir)
            (gg_dir / 'module/oasis_cli_receiver.py').write_text(_RECEIVER, encoding='utf-8')
            stage = Path(tempfile.mkdtemp(prefix='.oasis-graftcode-', dir=output.parent))
            staged = stage / output.name
            write_json(control / 'request.json', {'root': str(root), 'output': str(output), 'staged': str(staged),
                                                  'cwd': os.getcwd(), 'options': options, 'gateway_sha256': digest})
            if interrupted():
                raise KeyboardInterrupt
            try:
                _mark(owner, os.fsencode(run) + b'\n')
            except OSError as exc:
                keep = True
                raise CleanupUnconfirmed(f'Could not record source ownership: {exc}') from exc
            try:
                dispatch, executor = socket.socketpair()
                with dispatch, executor:
                    env['OASIS_CLI_DISPATCH_FD'] = str(dispatch.fileno())
                    supervise(_gateway_argv(gg), _worker_argv(control, executor.fileno()),
                              gateway_dir=gg_dir, worker_dir=control, gateway_env=env, worker_env=_worker_env(),
                              channel=(dispatch, executor), locks=(owner.fileno(), publisher.fileno()),
                              budget=budget, interrupted=interrupted)
            except CleanupUnconfirmed:
                keep = True
                raise
            except GatewayRunError as exc:
                raise GatewayRunError(f'Graftcode evaluation withheld: {exc} See Docs/GRAFTCODE.md for setup.'
                                      + _gateway_diagnostic(gg_dir)) from exc
            finally:
                if not keep:
                    keep = True
                    _confirm_source(repo, owner)
                    keep = False
            if interrupted():
                raise KeyboardInterrupt
            try:
                result = json.loads(read_bytes(control / 'result.json', 16 * 1024))
                status, reason = result['status'], result['reason']
            except (OSError, KeyError, ValueError, TypeError, RecursionError) as exc:
                raise GatewayRunError('Graftcode did not return a valid evaluator result; no result published.') from exc
            if status == 'failed' and isinstance(reason, str):
                return RepoResult(root.name, status, reason=reason), {}
            if status not in ('completed', 'skipped') or type(reason) is not str:
                raise GatewayRunError('Graftcode returned an invalid local evaluator result; no result published.')
            csv = staged if status == 'completed' else output
            _verify(csv, digest)
            report = summarize(read_csv(csv))
            completed = RepoResult(root.name, status, reason=reason, csv_path=str(output),
                                   manifest_path=str(destinations[-1]), summary_path=str(destinations[-2]))
            if status == 'completed':
                _publish(staged, output, interrupted)
            elif interrupted():
                raise KeyboardInterrupt
            return completed, report
        except CleanupUnconfirmed as exc:
            raise CleanupUnconfirmed(f'Graftcode evaluation withheld: {exc} Diagnostics retained at {run}; '
                                     f'leave {source_lock} in place until reconciled.') from exc
        finally:
            if not keep:
                _discard_temporary(stage, run)


def run_worker(argv: list[str]) -> int:
    """Private worker entry point; the inherited receiver socket gates all engine work."""
    if len(argv) != 2 or not argv[1].isascii() or not argv[1].isdecimal():
        return 2
    control = Path(argv[0]).resolve(strict=True)
    if control != Path.cwd() or control.stat().st_uid != os.geteuid() or stat.S_IMODE(control.stat().st_mode) != 0o700:
        return 2
    cancelled = False
    in_command = False
    run_command = subprocess.run

    def interrupt(signum, frame):
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            if in_command:
                raise KeyboardInterrupt

    def check():
        if cancelled:
            raise KeyboardInterrupt

    def command(*args, **kwargs):
        nonlocal in_command
        in_command = True
        try:
            check()
            return run_command(*args, **kwargs)
        finally:
            in_command = False

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        with socket.socket(fileno=int(argv[1])) as peer:
            if peer.family != socket.AF_UNIX or peer.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
                return 2
            in_command = True
            try:
                check()
                if peer.recv(1) != b'E':
                    return 2
            finally:
                in_command = False
            check()
            (control / 'started').write_text(f'{os.getpid()}\n', encoding='ascii')
            from .mutators import CATALOG
            from .orchestrator import run_repo

            request = json.loads(read_bytes(control / 'request.json', 64 * 1024))
            os.chdir(request['cwd'])
            options = request['options']
            options['operators'] = [CATALOG[key] for key in options['operators']]
            options['plugin_cache_dir'] = Path(options['plugin_cache_dir'])
            staged = Path(request['staged'])
            subprocess.run = command
            result = run_repo(Path(request['root']), staged.parent, output_csv=staged,
                              published_csv=Path(request['output']), local_gateway_sha256=request['gateway_sha256'],
                              **options)
            check()
            write_json(control / 'result.json', {'status': result.status, 'reason': result.reason[:4000]})
            peer.sendall(b'R')
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        subprocess.run = run_command
