"""Preset-only private access to the Oasis runner. Raw evidence stays on the host."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from .graftcode_client import MAX_WORKER_PAYLOAD, PROTOCOL, valid_preset
from .gui.jobs import ACTIVE, JobConflict, JobManager, _sync_directory
from .gui.store import ID, DatasetStore, parse_csv, private_dir, read_bytes, safe_path, write_json
from .hosted_artifacts import HostedStore
from .hosted_progress import public_progress
from .mutators import CATALOG_VERSION
from .reporter import CSV_COLUMNS

_OPERATOR = 'MUT-RES-002'  # Catalog's count >= 2 -> 1 operator.
_REPO_NAME = 'oasis-fixture'
_REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')
_MAX_REQUESTS = 128
_MAX_LEDGER_BYTES = 128 * 1024
_MAX_HOSTED_LEDGER_BYTES = 256 * 1024
_MAX_EVIDENCE_BYTES = 256 * 1024
_SHA256 = re.compile(r'[a-f0-9]{64}')
_REQUIRED_EVIDENCE = {'results.csv', 'results.summary.json', 'results.raw/module-0000/events.json'}
_RAW_EVIDENCE = re.compile(r'results\.raw/module-0000/(?:[0-9]{4}\.log|provider-lock\.hcl)')
_TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted'}
_HOSTED_FAULTS = {'job_failed', 'artifact_unverified', 'budget_exhausted', 'source_unavailable',
                  'cleanup_failed', 'worker_unavailable'}
_SOURCE = '''terraform {
  required_version = ">= 1.7"
}

resource "terraform_data" "sample" {
  count = 2
  input = "portfolio fixture"
}
'''
_TESTS = {
    'baseline': '''run "fixture_plan" {
  command = plan
}
''',
    'strengthened': '''run "fixture_plan" {
  command = plan

  assert {
    condition     = length(terraform_data.sample) == 2
    error_message = "Expected exactly two local terraform_data resources."
  }
}
''',
}


class WorkerError(RuntimeError):
    """An error safe to send across the remote boundary."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _valid_id(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _execution_env(sandbox: Path, engine: str) -> dict[str, str]:
    """Install only the selected operator-owned executable paths into a private env."""
    home, bin_dir, scratch = (sandbox / name for name in ('home', 'bin', 'tmp'))
    for directory in (home, bin_dir, scratch):
        directory.mkdir(mode=0o700)
    host_path = os.pathsep.join(part for part in os.get_exec_path() if part and Path(part).is_absolute())
    if not host_path or os.pathsep in str(bin_dir):
        raise WorkerError('worker_unavailable')
    # The service operator supplies a trusted, absolute executable PATH. Only
    # the two selected tools, not any host search directories, reach the child.
    for tool in ('git', engine):
        executable = shutil.which(tool, path=host_path)
        if executable is None:
            raise WorkerError('worker_unavailable')
        (bin_dir / tool).symlink_to(Path(executable).resolve(strict=True))
    config = sandbox / 'terraform.rc'
    config.write_text('disable_checkpoint = true\nprovider_installation {}\n', encoding='utf-8')
    return {
        'PATH': str(bin_dir), 'HOME': str(home), 'TMPDIR': str(scratch), 'LC_ALL': 'C',
        'XDG_CONFIG_HOME': str(home / 'config'), 'XDG_CACHE_HOME': str(home / 'cache'),
        'XDG_DATA_HOME': str(home / 'data'), 'PYTHONNOUSERSITE': '1', 'PYTHONUTF8': '1',
        'PYTHONDONTWRITEBYTECODE': '1', 'TF_CLI_CONFIG_FILE': str(config),
        'CHECKPOINT_DISABLE': '1', 'TF_IN_AUTOMATION': '1', 'TF_INPUT': '0',
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_ATTR_NOSYSTEM': '1',
        'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_COUNT': '3',
        'GIT_CONFIG_KEY_0': 'core.hooksPath', 'GIT_CONFIG_VALUE_0': os.devnull,
        'GIT_CONFIG_KEY_1': 'core.fsmonitor', 'GIT_CONFIG_VALUE_1': 'false',
        'GIT_CONFIG_KEY_2': 'protocol.allow', 'GIT_CONFIG_VALUE_2': 'never',
        'TOFU_CLI_CONFIG_FILE': str(config),
    }


def _fixture(sandbox: Path, preset: str) -> tuple[Path, dict[str, str]]:
    """Create the original exclusive provider-free fixture checkout."""
    sandbox.mkdir(mode=0o700)
    env = _execution_env(sandbox, 'terraform')
    repo = sandbox / _REPO_NAME
    repo.mkdir(mode=0o700)
    (repo / 'main.tf').write_text(_SOURCE, encoding='utf-8')
    (repo / 'main.tftest.hcl').write_text(_TESTS[preset], encoding='utf-8')
    for argv in (['init', '--quiet', '--template='], ['add', '--', 'main.tf', 'main.tftest.hcl'],
                 ['-c', 'user.name=Oasis Fixture', '-c', 'user.email=fixture@example.invalid',
                  'commit', '--quiet', '-m', 'Reviewed local fixture']):
        subprocess.run([str(sandbox / 'bin' / 'git'), *argv], cwd=repo, env=env, check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    return repo, env


def _public_csv(rows: list[dict]) -> str:
    """Publish only the bounded fixture row; have new/unexpected fields fail closed."""
    if len(rows) != 1:
        raise ValueError('unexpected fixture row count')
    row = rows[0]
    expected = {
        'repo_name': _REPO_NAME, 'file_mutated': 'main.tf', 'module_dir': '.', 'operator_id': _OPERATOR,
        'operator_category': 'resource', 'surface': 'R', 'resource_or_var': 'terraform_data.sample',
        'attribute': 'count', 'original_value': '2', 'mutated_value': '1', 'validate_status': 'valid',
        'record_type': 'mutant', 'catalog_version': CATALOG_VERSION, 'variable_name': '',
    }
    if (any(row.get(key) != value for key, value in expected.items())
            or not re.fullmatch(r'MUT-RES-002@main\.tf:[0-9]{1,4}:[a-f0-9]{12}', row['mutant_id'])
            or not _valid_id(_SHA256, row['source_sha256'])
            or row['test_status'] not in {'survived', 'killed_assert', 'killed_error'}
            or row['survival_reason'] not in {'no_coverage', 'unknown', 'n/a'}):
        raise ValueError('unexpected fixture row values')
    public = {key: row[key] for key in (
        *expected, 'mutant_id', 'source_sha256', 'test_status', 'survival_reason',
    )}
    for key in ('validate_seconds', 'test_seconds', 'total_seconds'):
        if len(row[key]) > 32 or not 0 <= float(row[key]) <= 60:
            raise ValueError('unexpected fixture timing')
        public[key] = row[key]
    # Keep the schema, but blank any field not explicitly approved, including
    # absolute local log paths and snippets of native command output.
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS, lineterminator='\n')
    writer.writeheader()
    writer.writerow(public)
    return output.getvalue()


class _RemoteStore(DatasetStore):
    """Keep the shared verifier, but bound fixture reads and seal publication."""

    def _manifest(self, identifier: str) -> tuple[Path, Path, bytes]:
        self._path(identifier, '.json')  # Require an internal opaque ID.
        artifacts = safe_path(self.root / 'jobs' / identifier / 'artifacts', self.root)
        path = artifacts / 'results.manifest.json'
        return artifacts, path, read_bytes(path, _MAX_EVIDENCE_BYTES)

    def _job_bundle(self, identifier: str) -> tuple[Path, Path, dict]:
        artifacts, path, data = self._manifest(identifier)
        try:
            manifest = json.loads(data)
        except RecursionError:
            raise ValueError('invalid fixture manifest') from None
        entries = manifest.get('artifacts_sha256') if isinstance(manifest, dict) else None
        if not isinstance(entries, dict) or len(entries) > 16 or not _REQUIRED_EVIDENCE <= entries.keys():
            raise ValueError('unexpected fixture evidence list')
        for relative, checksum in entries.items():
            if not (_valid_id(_SHA256, checksum)
                    and (relative in _REQUIRED_EVIDENCE or _RAW_EVIDENCE.fullmatch(relative))):
                raise ValueError('unexpected fixture evidence entry')
            # The general verification below uses normal file reads. Refuse
            # FIFOs, special files, symlinks, and oversized inputs first.
            read_bytes(artifacts / relative, _MAX_EVIDENCE_BYTES)
        return artifacts, path, manifest

    def publish_job(self, identifier: str, name: str) -> dict:
        _, _, original = self._manifest(identifier)
        seal_path = self._path(identifier, '.seal.json')
        seal = {'sha256': _digest(original)}
        if seal_path.exists() and json.loads(read_bytes(seal_path, 128)) != seal:
            raise ValueError('completion manifest changed since publication')
        dataset = super().publish_job(identifier, name)
        if dataset['provenance']['kind'] != 'verified' or self._manifest(identifier)[2] != original:
            raise ValueError('completion manifest changed during publication')
        if not seal_path.exists():
            write_json(seal_path, seal)
        return dataset

    def read_verified_result(self, identifier: str) -> tuple[str, dict]:
        artifacts, _, data = self._manifest(identifier)
        seal = json.loads(read_bytes(self._path(identifier, '.seal.json'), 128))
        if seal != {'sha256': _digest(data)}:
            raise ValueError('completion manifest changed since publication')
        try:
            dataset = self.get(identifier)  # Reuse checksum and dataset verification each time.
        except AttributeError:
            raise ValueError('invalid dataset metadata') from None
        if dataset['provenance']['kind'] != 'verified':
            raise ValueError('unverified dataset')
        manifest = json.loads(data)
        original = self.csv_bytes(identifier)
        report = read_bytes(artifacts / 'results.summary.json', _MAX_EVIDENCE_BYTES)
        if (_digest(original) != manifest['csv_sha256']
                or _digest(report) != manifest['artifacts_sha256']['results.summary.json']):
            raise ValueError('fixture report changed during read')
        csv_text = _public_csv(parse_csv(original.decode('utf-8')))
        summary = json.loads(report)
        if summary != dataset['summary'] or summary['validation_problems']:
            raise ValueError('unexpected fixture summary')
        return csv_text, summary


class RemoteWorker:
    """Run fixed fixtures or scoped operator profiles on one private worker."""

    def __init__(self, state_dir: Path, *, python_executable: Path | None = None,
                 team_id: str | None = None, profile_file: Path | None = None,
                 bundle_dir: Path | None = None, runtime_dir: Path | None = None):
        # Do not resolve a venv executable's symlink: its pathname selects the venv.
        self._python = Path(sys.executable if python_executable is None else python_executable).absolute()
        self._mutex = threading.RLock()
        self._closed = False
        self._io_failed = False
        self._team = team_id
        self._profiles = None
        self._runtime = None
        self._bundles = None
        settings = (team_id, profile_file, bundle_dir, runtime_dir)
        if any(value is not None for value in settings):
            if team_id is None or profile_file is None or bundle_dir is None or runtime_dir is None:
                raise WorkerError('worker_unavailable')
            try:
                from .hosted_profiles import load_profiles
                self._profiles = load_profiles(profile_file, bundle_dir, team_id)
                if not runtime_dir.is_absolute() or not bundle_dir.is_absolute() or not profile_file.is_absolute():
                    raise ValueError('hosted mounts must be absolute')
                self._runtime = safe_path(runtime_dir).resolve(strict=True)
                self._bundles = safe_path(bundle_dir).resolve(strict=True)
                runtime = self._runtime.stat()
                if (not stat.S_ISDIR(runtime.st_mode) or runtime.st_uid != os.getuid()
                        or runtime.st_mode & 0o077 or not os.access(self._runtime, os.W_OK | os.X_OK)):
                    raise ValueError('invalid disposable mount')
                writable = (safe_path(state_dir).resolve(), self._runtime)
                for a, b in ((writable[0], writable[1]), *((directory, self._bundles) for directory in writable)):
                    if a.is_relative_to(b) or b.is_relative_to(a):
                        raise ValueError('hosted mounts must not overlap')
                if any(profile_file.resolve().is_relative_to(directory) for directory in writable):
                    raise ValueError('profile cannot be stored in a writable mount')
            except (ImportError, OSError, TypeError, ValueError, RecursionError):
                raise WorkerError('worker_unavailable') from None
        try:
            self._root = private_dir(state_dir)
            self._fixtures = private_dir(self._root / 'fixtures')
            self._ledger = self._root / 'requests.json'
            if self._profiles is None:
                self._store = _RemoteStore(self._root / 'execution', sources={})
            else:
                self._store = HostedStore(self._root / 'execution', sources={})
            self._manager = JobManager(self._store, state_guard=self._bind_state)
        except JobConflict:
            raise WorkerError('busy') from None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise WorkerError('state_unavailable') from None
        try:
            self._requests = self._load_requests()
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self._manager.close()
            raise WorkerError('state_unavailable') from None

    def _bind_state(self) -> None:
        """Check the durable mode and team under the existing instance lock."""
        marker = self._root / 'hosted-team.json'
        expected = {'version': 1, 'team_id': self._team}
        try:
            saved = json.loads(read_bytes(marker, 1024))
        except FileNotFoundError:
            if self._profiles is None:
                return
            if (self._ledger.exists() or any(self._fixtures.iterdir())
                    or any((self._store.root / 'jobs').iterdir()) or any(self._store.datasets.iterdir())):
                raise ValueError('existing state belongs to a different worker mode') from None
            write_json(marker, expected)
            _sync_directory(self._root)
            return
        if self._profiles is None or saved != expected:
            raise ValueError('state is bound to another worker')

    def _load_requests(self) -> dict[str, dict]:
        # JobManager's private instance lock is already held. A missing ledger
        # is only a fresh install if there is no sign of previous execution.
        limit = _MAX_LEDGER_BYTES if self._profiles is None else _MAX_HOSTED_LEDGER_BYTES
        try:
            ledger = json.loads(read_bytes(self._ledger, limit))
        except FileNotFoundError:
            if (any(self._manager.root.iterdir()) or any(self._fixtures.iterdir())
                    or any(self._store.datasets.iterdir())):
                raise ValueError('missing request history') from None
            return {}
        requests = ledger['requests']
        fields = {'job_id', 'preset', 'local_id', 'launch_failed'}
        if self._profiles is not None:
            fields.add('profile')
        if ledger['version'] != (2 if self._profiles is not None else 1) or not isinstance(requests, dict) or len(requests) > _MAX_REQUESTS:
            raise ValueError('invalid request history')
        job_ids, attached = set(), set()
        uncertain = False
        for request_id, record in requests.items():
            if (not _valid_id(ID if self._profiles is not None else _REQUEST_ID, request_id)
                    or not isinstance(record, dict) or set(record) != fields
                    or not _valid_id(ID, record['job_id']) or record['job_id'] in job_ids
                    or not valid_preset(record['preset'])
                    or type(record['launch_failed']) is not bool):
                raise ValueError('invalid request record')
            if self._profiles is not None:
                from .hosted_profiles import parse_profile
                parse_profile(record['preset'], record['profile'])
            elif record['preset'] not in _TESTS:
                raise ValueError('invalid fixture request record')
            job_ids.add(record['job_id'])
            local_id = record['local_id']
            if local_id is None:
                uncertain |= not record['launch_failed']
            elif not _valid_id(ID, local_id) or local_id in attached or record['launch_failed']:
                raise ValueError('invalid local job association')
            else:
                attached.add(local_id)
        known = {job['id']: job for job in self._manager.list()}
        if not attached <= known.keys() or (known.keys() - attached and not uncertain):
            raise ValueError('unexpected local job history')
        if self._profiles is not None:
            for record in requests.values():
                if record['local_id'] is None:
                    continue
                config = known[record['local_id']]['config']['hosted']
                if (config['preset'] != record['preset'] or config['profile'] != record['profile']
                        or Path(config['workspace']).name != 'job-' + record['job_id']):
                    raise ValueError('hosted request does not match its sealed job definition')
        return requests

    def _commit_request(self, request_id: str, record: dict) -> None:
        requests = {**self._requests, request_id: record}
        try:
            write_json(self._ledger, {'version': 2 if self._profiles is not None else 1, 'requests': requests})
            _sync_directory(self._root)  # Persist the reservation before launch.
        except (OSError, ValueError):
            self._io_failed = True
            raise WorkerError('state_unavailable') from None
        self._requests = requests

    def _ensure_open(self) -> None:
        if self._closed:
            raise WorkerError('worker_closed')
        if self._io_failed:
            raise WorkerError('state_unavailable')

    def _record(self, job_id: str) -> dict:
        self._ensure_open()
        if not _valid_id(ID, job_id):
            raise WorkerError('invalid_job_id')
        for record in self._requests.values():
            if record['job_id'] == job_id:
                return record
        raise WorkerError('unknown_job')

    def _job(self, record: dict, *, cancel: bool = False) -> dict:
        if record['local_id'] is None:
            return {'state': 'failed' if record['launch_failed'] else 'interrupted'}
        try:
            read = self._manager.cancel if cancel else self._manager.get
            return read(record['local_id'])
        except (OSError, ValueError, KeyError, TypeError):
            raise WorkerError('state_unavailable') from None

    @staticmethod
    def _job_state(job: dict) -> str:
        state = job.get('state')
        if not isinstance(state, str) or (state not in ACTIVE and state not in _TERMINAL):
            raise WorkerError('state_unavailable')
        return state

    def _snapshot(self, record: dict, job: dict, *, include_result: bool = False) -> dict:
        state = self._job_state(job)
        if include_result and state != 'completed':
            raise WorkerError('job_not_completed')
        snapshot = {'job_id': record['job_id'], 'preset': record['preset'], 'state': state}
        hosted = 'profile' in record
        if hosted:
            snapshot['source'] = {key: record['profile'][key] for key in ('github_repository_id', 'commit_sha', 'engine')}
            snapshot['progress'] = public_progress(job.get('progress'), state)
        if state == 'completed':
            # The generic job state is not proof of a publishable preset result.
            # Reverify on every public read, including after restart.
            try:
                local_id = record['local_id']
                if job['dataset_id'] != local_id:
                    raise ValueError('unexpected dataset')
                if isinstance(self._store, HostedStore):
                    csv_text, summary = self._store.read_verified_result(local_id, record['preset'], record['profile'])
                else:
                    csv_text, summary = self._store.read_verified_result(local_id)
                complete = {**snapshot, 'csv': csv_text, 'csv_redacted': True,
                            'csv_sha256': _digest(csv_text.encode('utf-8')), 'summary': summary}
                if hosted:
                    envelope = {'protocol': PROTOCOL, 'ok': True, 'job': complete}
                    size = len(json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8'))
                    if size > MAX_WORKER_PAYLOAD:
                        if include_result:
                            raise WorkerError('artifact_too_large')
                        snapshot.update(state='failed', fault_code='artifact_too_large',
                                        progress=public_progress(job.get('progress'), 'failed'))
                        return snapshot
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                if include_result:
                    raise WorkerError('artifact_unverified') from None
                snapshot.update(state='failed', fault_code='artifact_unverified')
                if hosted:
                    snapshot['progress'] = public_progress(job.get('progress'), 'failed')
            else:
                if include_result:
                    return complete
        elif state == 'failed':
            snapshot['fault_code'] = 'worker_unavailable' if record['launch_failed'] else 'job_failed'
            code = job.get('fault_code')
            if hosted and isinstance(code, str) and code in _HOSTED_FAULTS:
                snapshot['fault_code'] = code
        elif state == 'interrupted':
            snapshot['fault_code'] = 'launch_uncertain'
        return snapshot

    def start(self, request_id: str, preset: str) -> dict:
        if not _valid_id(ID if self._profiles is not None else _REQUEST_ID, request_id):
            raise WorkerError('invalid_request_id')
        if not valid_preset(preset):
            raise WorkerError('invalid_preset')
        with self._mutex:
            self._ensure_open()
            existing = self._requests.get(request_id)
            if existing is not None:
                if existing['preset'] != preset:
                    raise WorkerError('request_conflict')
                return self._snapshot(existing, self._job(existing))
            if preset not in (_TESTS if self._profiles is None else self._profiles):
                raise WorkerError('invalid_preset')
            approved = self._profiles[preset] if self._profiles is not None else None
            if approved is not None and any(record['preset'] == preset and record['profile'] != approved.to_config()
                                            for record in self._requests.values()):
                raise WorkerError('profile_changed')
            for record in reversed(tuple(self._requests.values())):
                state = self._job_state(self._job(record))
                if state == 'interrupted':
                    raise WorkerError('launch_uncertain')
                if state in ACTIVE:
                    raise WorkerError('busy')
            if len(self._requests) >= _MAX_REQUESTS:
                raise WorkerError('capacity')
            if not self._python.is_file() or not os.access(self._python, os.X_OK):
                raise WorkerError('worker_unavailable')
            record = {'job_id': uuid.uuid4().hex, 'preset': preset, 'local_id': None, 'launch_failed': False}
            if approved is not None:
                record['profile'] = approved.to_config()
            # Reserve before any work can launch. A crash or lost submit reply
            # leaves this exact ID interrupted and blocks all new execution.
            self._commit_request(request_id, record)
            hosted = None
            sandbox = None
            disposable_created = False
            try:
                if approved is None:
                    sandbox = safe_path(self._fixtures / record['job_id'], self._fixtures)
                    repo, env = _fixture(sandbox, preset)
                    body = {'target_path': str(repo), 'engine': 'terraform', 'operators': [_OPERATOR],
                            'test_directory': 'tests', 'acknowledge_execution': True, 'max_mutants': 1,
                            'timeout': 8, 'init_timeout': 8, 'init_attempts': 1, 'budget_seconds': 25}
                else:
                    assert self._runtime is not None and self._bundles is not None
                    sandbox = safe_path(self._runtime / ('job-' + record['job_id']), self._runtime)
                    sandbox.mkdir(mode=0o700)
                    disposable_created = True
                    env = _execution_env(sandbox, approved.engine)
                    hosted = {'preset': preset, 'profile': record['profile'], 'workspace': str(sandbox),
                              'bundle_dir': str(self._bundles)}
                    body = {'target_path': str(sandbox / 'source' / approved.target_dir),
                            'budget_seconds': approved.budget_seconds}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                if disposable_created and sandbox is not None:
                    try:
                        shutil.rmtree(sandbox)
                    except OSError:
                        raise WorkerError('launch_uncertain') from None  # Retain the reservation.
                record = {**record, 'launch_failed': True}  # No worker could have launched yet.
                self._commit_request(request_id, record)
                return self._snapshot(record, self._job(record))
            try:
                options = {} if hosted is None else {'hosted': hosted}
                job = self._manager.submit(body, worker_env=env, python_executable=self._python, **options)
                local_id = job['id']
                if not _valid_id(ID, local_id):
                    raise ValueError('invalid local job ID')
                if hosted is not None and job['state'] == 'failed' and job['started_at'] is None:
                    # Popen failed before engine execution could own the workspace.
                    assert sandbox is not None
                    shutil.rmtree(sandbox)
            except (OSError, ValueError, KeyError, TypeError, JobConflict):
                raise WorkerError('launch_uncertain') from None
            record = {**record, 'local_id': local_id}
            self._commit_request(request_id, record)
            return self._snapshot(record, job)

    def status(self, job_id: str) -> dict:
        with self._mutex:
            record = self._record(job_id)
            return self._snapshot(record, self._job(record))

    def cancel(self, job_id: str) -> dict:
        with self._mutex:
            record = self._record(job_id)
            return self._snapshot(record, self._job(record, cancel=True))

    def result(self, job_id: str) -> dict:
        with self._mutex:
            record = self._record(job_id)
            return self._snapshot(record, self._job(record), include_result=True)

    def close(self) -> None:
        with self._mutex:
            if not self._closed:
                self._closed = True
                try:
                    self._manager.close()
                except (OSError, ValueError, KeyError, TypeError):
                    raise WorkerError('state_unavailable') from None
