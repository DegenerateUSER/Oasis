"""Persist a user-owned run before contacting the Graftcode worker."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ..graftcode_client import GraftcodeError
from ..gui.store import private_dir, safe_path
from .config import Profile
from .github import Identity, Repository

ACTIVE = ('queued', 'dispatching', 'running', 'cancelling')
TERMINAL = ('completed', 'failed', 'cancelled', 'interrupted')
ID = re.compile(r'[a-f0-9]{32}\Z')
SHA256 = re.compile(r'[a-f0-9]{64}\Z')
PHASE = re.compile(r'[a-z][a-z0-9_-]{0,39}\Z')
LOGGER = logging.getLogger(__name__)


class Conflict(ValueError):
    pass


class Journal:
    def __init__(self, directory: Path):
        self.directory = private_dir(directory)
        self.path = safe_path(self.directory / 'workspace.sqlite3', self.directory)
        fd = os.open(self.path, os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS account (
                    id INTEGER PRIMARY KEY, login TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS connection (
                    user_id INTEGER NOT NULL REFERENCES account(id),
                    repository_id INTEGER NOT NULL,
                    PRIMARY KEY(user_id, repository_id)
                );
                CREATE TABLE IF NOT EXISTS runner_request (
                    user_id INTEGER NOT NULL,
                    repository_id INTEGER NOT NULL,
                    repository TEXT NOT NULL,
                    requested REAL NOT NULL,
                    PRIMARY KEY(user_id, repository_id),
                    FOREIGN KEY(user_id, repository_id) REFERENCES connection(user_id, repository_id)
                );
                CREATE TABLE IF NOT EXISTS run (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    repository_id INTEGER NOT NULL,
                    repository TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    preset TEXT NOT NULL,
                    budget_seconds INTEGER NOT NULL,
                    client_id TEXT NOT NULL,
                    gateway_id TEXT,
                    state TEXT NOT NULL,
                    status TEXT,
                    created REAL NOT NULL,
                    updated REAL NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    result TEXT,
                    UNIQUE(user_id, client_id),
                    FOREIGN KEY(user_id, repository_id) REFERENCES connection(user_id, repository_id)
                );
                CREATE INDEX IF NOT EXISTS user_runs ON run(user_id, created DESC);
                CREATE INDEX IF NOT EXISTS queue_runs ON run(state, created);
            ''')

    @contextlib.contextmanager
    def db(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                yield db

    def acquire(self):
        lock = safe_path(self.directory / 'workspace.lock', self.directory).open('a+b')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise RuntimeError('another supervisor owns this workspace') from None
        return lock

    def account(self, user: Identity) -> None:
        with self.db() as db:
            db.execute('INSERT INTO account VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET login=excluded.login',
                       (user.id, user.login))

    def connect(self, user: int, repository: int) -> None:
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO connection VALUES (?, ?)', (user, repository))

    def connections(self, user: int) -> set[int]:
        with self.db() as db:
            return {row['repository_id'] for row in db.execute(
                'SELECT repository_id FROM connection WHERE user_id=?', (user,))}

    def request_runner(self, user: int, repo: Repository) -> None:
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM connection WHERE user_id=? AND repository_id=?',
                          (user, repo.id)).fetchone() is None:
                raise Conflict('connect_first')
            db.execute('INSERT OR IGNORE INTO runner_request VALUES (?, ?, ?, ?)',
                       (user, repo.id, repo.name, time.time()))

    def runner_requests(self, user: int) -> set[int]:
        with self.db() as db:
            return {row['repository_id'] for row in db.execute(
                'SELECT repository_id FROM runner_request WHERE user_id=?', (user,))}

    def pending_runner_reviews(self, approved: set[int]) -> list[dict]:
        with self.db() as db:
            requests = db.execute('''SELECT r.repository_id, r.repository, r.requested, account.login
                                    FROM runner_request AS r JOIN account ON account.id=r.user_id
                                    ORDER BY r.requested DESC LIMIT 100''')
            return [{**dict(row), 'repository_id': str(row['repository_id'])} for row in requests
                    if row['repository_id'] not in approved]

    @staticmethod
    def summary(run: sqlite3.Row) -> dict:
        status = json.loads(run['status']) if run['status'] else {}
        if time.time() - run['updated'] > 30 or run['state'] not in ('running', 'cancelling'):
            status.pop('eta_seconds', None)
            status.pop('job_eta_seconds', None)
        return {**status, **{key: run[key] for key in (
            'id', 'repository', 'revision', 'preset', 'budget_seconds', 'state', 'created', 'updated'
        )}, 'repository_id': str(run['repository_id']),
            'has_result': run['result'] is not None, 'cancel_requested': bool(run['cancel_requested'])}

    def _owned(self, db, user: int, run_id: str):
        if not ID.fullmatch(run_id):
            raise KeyError('unknown_run')
        row = db.execute('SELECT * FROM run WHERE id=? AND user_id=?', (run_id, user)).fetchone()
        if row is None:
            raise KeyError('unknown_run')
        return row

    def list_runs(self, user: int) -> list[dict]:
        with self.db() as db:
            return [self.summary(run) for run in db.execute(
                'SELECT * FROM run WHERE user_id=? ORDER BY created DESC LIMIT 50', (user,))]

    def submit(self, user: int, repository: Repository, profile: Profile, client_id: str) -> dict:
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM run WHERE user_id=? AND client_id=?', (user, client_id)).fetchone()
            if previous is not None:
                if previous['preset'] != profile.preset or previous['revision'] != profile.revision:
                    raise Conflict('request_conflict')
                return self.summary(previous)
            if db.execute('SELECT 1 FROM connection WHERE user_id=? AND repository_id=?',
                          (user, repository.id)).fetchone() is None:
                raise Conflict('connect_first')
            active = "state IN ('queued','dispatching','running','cancelling')"
            if db.execute(f'SELECT 1 FROM run WHERE {active} AND user_id=?', (user,)).fetchone():
                raise Conflict('active_run')
            if db.execute(f'SELECT COUNT(*) FROM run WHERE {active}').fetchone()[0] >= 10:
                raise Conflict('queue_full')
            if db.execute('SELECT COUNT(*) FROM run').fetchone()[0] >= 1000:
                raise Conflict('retention_limit')
            run_id, now = uuid4().hex, time.time()
            db.execute('''INSERT INTO run
                (id,user_id,repository_id,repository,revision,preset,budget_seconds,client_id,state,created,updated)
                VALUES (?,?,?,?,?,?,?,?,'queued',?,?)''',
                (run_id, user, repository.id, repository.name, profile.revision, profile.preset,
                 profile.budget_seconds, client_id, now, now))
            return self.summary(self._owned(db, user, run_id))

    def cancel(self, user: int, run_id: str) -> dict:
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            run = self._owned(db, user, run_id)
            if run['state'] in ACTIVE:
                if run['state'] == 'queued' and run['gateway_id'] is None:
                    db.execute("UPDATE run SET state='cancelled', status=NULL, updated=? WHERE id=?",
                               (time.time(), run_id))
                else:
                    db.execute('UPDATE run SET cancel_requested=1, updated=? WHERE id=?', (time.time(), run_id))
            return self.summary(self._owned(db, user, run_id))

    def export(self, user: int, run_id: str) -> dict:
        with self.db() as db:
            run = self._owned(db, user, run_id)
            if run['state'] != 'completed' or not run['result']:
                raise Conflict('result_unavailable')
            try:
                result = json.loads(run['result'])
                digest = result['csv_sha256']
                actual = hashlib.sha256(result['csv'].encode('utf-8')).hexdigest()
                if (not isinstance(digest, str) or not SHA256.fullmatch(digest) or not hmac.compare_digest(actual, digest)
                        or result.get('repository_id') != run['repository_id'] or result.get('revision') != run['revision']):
                    raise ValueError
            except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
                raise Conflict('artifact_integrity') from None
            return result

    def claim(self):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            run = db.execute('''SELECT * FROM run WHERE state IN ('queued','dispatching','running','cancelling')
                ORDER BY state='queued', created, id LIMIT 1''').fetchone()
            if run is not None and run['state'] == 'queued':
                db.execute("UPDATE run SET state='dispatching', status=NULL, updated=? WHERE id=?",
                           (time.time(), run['id']))
            return run

    def record(self, identifier: str, state: str, *, gateway_id: str | None = None,
               status: dict | None = None, result: dict | None = None) -> None:
        with self.db() as db:
            db.execute('''UPDATE run SET
                          state=CASE WHEN ?='queued' AND cancel_requested=1 AND gateway_id IS NULL THEN 'cancelled' ELSE ? END,
                          gateway_id=COALESCE(?,gateway_id), status=?, result=?, updated=?
                          WHERE id=? AND state IN ('dispatching','running','cancelling')''',
                       (state, state, gateway_id, json.dumps(status, allow_nan=False) if status else None,
                        json.dumps(result, allow_nan=False) if result else None, time.time(), identifier))


def _progress(snapshot: dict) -> dict:
    values = snapshot.get('progress')
    if not isinstance(values, dict):
        return {}
    report = {}
    phase = values.get('phase')
    if isinstance(phase, str) and PHASE.fullmatch(phase):
        report['phase'] = phase
    modules_completed, modules_total = values.get('modules_completed'), values.get('modules_total')
    if type(modules_completed) is int and type(modules_total) is int and 0 <= modules_completed <= modules_total <= 50000:
        report.update(modules_completed=modules_completed, modules_total=modules_total)
    timestamp = values.get('updated_at')
    observed = 0.0
    if isinstance(timestamp, str) and 20 <= len(timestamp) <= 32 and timestamp.endswith('Z'):
        try:
            observed = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    if observed:
        report['progress_at'] = observed
    job_eta, job_samples = values.get('job_eta_seconds'), values.get('job_eta_samples')
    if (type(job_eta) is int and 0 <= job_eta <= 86400 and type(job_samples) is int
            and type(modules_completed) is int and type(modules_total) is int
            and 3 <= job_samples <= modules_completed < modules_total <= 50000
            and -5 <= time.time() - observed <= 120):
        report['job_eta_seconds'] = job_eta
        report['job_eta_samples'] = job_samples
    completed, total = values.get('completed'), values.get('total')
    if type(completed) is int and type(total) is int and 0 <= completed <= total <= 50000 and total > 0:
        report.update(completed=completed, total=total)
        eta = values.get('eta_seconds')
        samples = values.get('eta_samples')
        if (type(eta) is int and 0 <= eta <= 86400 and type(samples) is int and 3 <= samples <= completed < total
                and values.get('eta_scope') == 'module_mutations' and -5 <= time.time() - observed <= 120):
            report['eta_seconds'] = eta
            report['eta_samples'] = samples
    return report


class Supervisor:
    def __init__(self, journal: Journal, factory, profiles: dict[str, Profile], interval=2.0):
        self.journal, self.factory, self.interval = journal, factory, interval
        self.profiles = profiles
        self._reachable = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name='oasis-gateway-supervisor', daemon=True)

    @property
    def ready(self) -> bool:
        return time.monotonic() - self._reachable < 30 if self._reachable else False

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._thread.join()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except sqlite3.Error as error:
                LOGGER.error('Oasis job journal unavailable (%s)', type(error).__name__)
            self._stop.wait(self.interval)

    def tick(self):
        run = self.journal.claim()
        if run is None and self.ready and time.monotonic() - self._reachable < 15:
            return
        try:
            with contextlib.closing(self.factory()) as gateway:
                gateway.connect()
                self._reachable = time.monotonic()
                if run is not None:
                    self._process(gateway, run)
        except (GraftcodeError, OSError, ValueError) as error:
            code = str(error) if isinstance(error, GraftcodeError) else 'gateway_unavailable'
            if code == 'busy' and run is not None and run['gateway_id'] is None:
                self.journal.record(run['id'], 'queued', status={'problem': 'runner_busy'})
                return
            if code in {'artifact_integrity', 'artifact_unverified', 'artifact_too_large', 'worker_identity_mismatch',
                        'invalid_preset', 'invalid_worker_state', 'profile_changed', 'unknown_job', 'request_conflict', 'capacity',
                        'launch_uncertain'} and run is not None:
                terminal = 'interrupted' if code == 'launch_uncertain' else 'failed'
                self.journal.record(run['id'], terminal, status={'problem': code})
                return
            self._reachable = 0.0
            if run is not None:
                self.journal.record(run['id'], 'running' if run['gateway_id'] else 'dispatching',
                                    status={'problem': 'gateway_unavailable'})

    @staticmethod
    def _identity(run, snapshot: dict, expected_id=None) -> str:
        gateway_id = snapshot.get('job_id')
        source = snapshot.get('source')
        if (not isinstance(gateway_id, str) or not ID.fullmatch(gateway_id)
                or expected_id is not None and expected_id != gateway_id
                or snapshot.get('preset') != run['preset']
                or not isinstance(source, dict)
                or source.get('github_repository_id') != str(run['repository_id'])
                or source.get('commit_sha') != run['revision']
                or source.get('engine') not in ('terraform', 'tofu')):
            raise GraftcodeError('worker_identity_mismatch')
        return gateway_id

    def _process(self, gateway, run) -> None:
        gateway_id = run['gateway_id']
        if gateway_id is None:
            profile = self.profiles.get(run['preset'])
            if not profile or (profile.repository_id, profile.revision) != (run['repository_id'], run['revision']):
                raise GraftcodeError('profile_changed')
            snapshot = gateway.start(run['id'], run['preset'])
            gateway_id = self._identity(run, snapshot)
            self.journal.record(run['id'], 'dispatching', gateway_id=gateway_id)
        elif run['cancel_requested']:
            snapshot = gateway.cancel(gateway_id)
        else:
            snapshot = gateway.status(gateway_id)
        self._identity(run, snapshot, gateway_id)
        state = snapshot.get('state')
        if state not in ('queued', 'running', 'cancelling', *TERMINAL):
            raise GraftcodeError('invalid_worker_state')
        progress = _progress(snapshot)
        if state in ('failed', 'interrupted'):
            fault = snapshot.get('fault_code')
            if isinstance(fault, str) and PHASE.fullmatch(fault):
                progress['problem'] = fault
        if state == 'completed':
            result = gateway.result(gateway_id)
            self._identity(run, result, gateway_id)
            keys = ('csv', 'csv_sha256', 'summary', 'preset', 'source')
            if any(key not in result for key in keys) or result.get('csv_redacted') is not True:
                raise GraftcodeError('artifact_integrity')
            self.journal.record(run['id'], state, gateway_id=gateway_id, status=progress,
                                result={**{key: result[key] for key in keys},
                                        'repository_id': run['repository_id'], 'revision': run['revision']})
            return
        local_state = 'dispatching' if state == 'queued' else state
        self.journal.record(run['id'], local_state, gateway_id=gateway_id, status=progress)
