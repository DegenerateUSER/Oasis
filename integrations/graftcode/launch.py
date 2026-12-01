"""Fail-closed startup/readiness for the optional Linux Graftcode worker image."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from tfmutate.graftcode_client import HOSTED_ENV, GraftcodeClient, GraftcodeError, read_token

GATEWAY = '/opt/graftcode/bin/gg'
WORK_PORT = '16411'
PS = Path('/bin/ps')
TOOLS = 'oasis_start,oasis_status,oasis_cancel,oasis_result'


class NotReady(RuntimeError):
    pass


def require_procps(path: Path = PS) -> None:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise NotReady('procps is required: /bin/ps is missing or not executable')
    options = {'check': True, 'timeout': 2, 'capture_output': True, 'text': True,
               'env': {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}}
    try:
        version = subprocess.run([str(path), '--version'], **options).stdout
        if 'procps' not in version.lower():
            raise NotReady('procps is required: /bin/ps is not procps')
        listing = subprocess.run([str(path), '-axo', 'pid=,pgid=,stat='], **options).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise NotReady('procps /bin/ps process-group inspection failed') from None
    rows = [line.split() for line in listing.splitlines() if line.strip()]
    if (not rows or any(len(row) != 3 or not row[0].isdigit() or not row[1].isdigit() for row in rows)
            or not any(row[0] == str(os.getpid()) for row in rows)):
        raise NotReady('procps /bin/ps returned invalid process-group data')


def private_directory(variable: str) -> Path:
    path = Path(os.environ.get(variable, ''))
    if not path.is_absolute() or path.is_symlink():
        raise NotReady(f'{variable} must name an absolute private directory')
    info = path.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or not os.access(path, os.W_OK | os.X_OK)):
        raise NotReady(f'{variable} must be writable and owned only by the worker UID')
    return path


def hosted_environment(scratch: Path, state: Path | None = None) -> dict[str, str]:
    options = {name: os.environ[name] for name in HOSTED_ENV if name in os.environ}
    if not options:
        return {}
    if len(options) != len(HOSTED_ENV) or not all(options.values()):
        raise NotReady('set all hosted settings or none')
    from tfmutate.hosted_profiles import load_profiles
    from tfmutate.runner import check_pinned_version

    team, profile, bundles = (options[name] for name in HOSTED_ENV)
    profiles = load_profiles(Path(profile), Path(bundles), team)
    approved = (Path(profile).resolve(), Path(bundles).resolve())
    writable = (scratch.resolve(),) if state is None else (scratch.resolve(), state.resolve())
    if any(a.is_relative_to(b) or b.is_relative_to(a) for a in writable for b in approved):
        raise NotReady('hosted input mounts cannot overlap writable state or runtime')
    if any(not (os.statvfs(path).f_flag & os.ST_RDONLY) for path in approved):
        raise NotReady('hosted inputs must be on read-only mounts')
    for engine in {entry.engine for entry in profiles.values()}:
        if not check_pinned_version(engine).ok:
            raise NotReady('approved engine is missing or not at its pinned version')
    options['OASIS_REMOTE_RUNTIME_DIR'] = str(scratch)
    return options


def main(args: list[str]) -> int:
    if args not in ([], ['--preflight'], ['--healthcheck']):
        print('usage: launch.py [--preflight|--healthcheck]', file=sys.stderr)
        return 2
    try:
        require_procps()
        if sys.platform != 'linux' or os.getuid() == 0:
            raise NotReady('run the Gateway worker on Linux as a non-root UID')
        state = private_directory('OASIS_REMOTE_STATE_DIR')
        scratch = private_directory('OASIS_REMOTE_RUNTIME_DIR')
        if (scratch.resolve().is_relative_to(state.resolve()) or state.resolve().is_relative_to(scratch.resolve())):
            raise NotReady('the persistent state and runtime scratch directories must not overlap')
        hosted = hosted_environment(scratch, state)
        token_file = Path(os.environ.get('OASIS_REMOTE_TOKEN_FILE', ''))
        if not token_file.is_absolute():
            raise NotReady('OASIS_REMOTE_TOKEN_FILE must be an absolute path')
        token = read_token(token_file)
        if args == ['--healthcheck']:
            client = GraftcodeClient(f'http://127.0.0.1:{WORK_PORT}/mcp', token, timeout=3)
            try:
                client.connect()
            finally:
                client.close()
            return 0
        if args == ['--preflight']:
            return 0
        library = Path(sysconfig.get_config_var('LIBDIR')) / sysconfig.get_config_var('LDLIBRARY')
        if not library.is_file():
            raise NotReady('the Python shared library for Gateway is missing')
        if not os.access(GATEWAY, os.X_OK):
            raise NotReady('the pinned Gateway executable is missing')
        # Gateway byte-compiles the receiver even with PYTHONDONTWRITEBYTECODE.
        # Put both that cache and the extracted Gateway runtime on a private tmpfs.
        work = Path(tempfile.mkdtemp(prefix='gateway-', dir=scratch))
        receiver = shutil.copytree(Path(__file__).with_name('receiver'), work / 'receiver')
        env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(work), 'TMPDIR': str(work), 'LC_ALL': 'C',
               'PYTHONHOME': sys.base_prefix, 'PYTHONDONTWRITEBYTECODE': '1',
               'PYTHONPATH': sysconfig.get_path('purelib'), 'HYPERTUBE_PYTHON_RUNTIME_PATH': str(library),
               'OASIS_REMOTE_STATE_DIR': str(state), 'OASIS_REMOTE_TOKEN_FILE': str(token_file),
               'OASIS_REMOTE_PYTHON': sys.executable, **hosted}
        os.chdir(work)
        os.execve(GATEWAY, [GATEWAY, '--runtime', 'python', '--modules', str(receiver), '--GSMU=0', '--GV=0',
                            '--noVersioning', '--port', WORK_PORT, '--httpPort', '16412', '--types',
                            'oasis_receiver.OasisWorker', '--methods', TOOLS, '--verbosity', 'warning'], env)
    except NotReady as exc:
        print(f'Oasis worker not ready: {exc}', file=sys.stderr)
    except GraftcodeError as exc:
        print(f'Oasis worker not ready: {exc}', file=sys.stderr)
    except (OSError, ValueError):
        print('Oasis worker not ready: runtime, storage or token-file configuration failed', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
