import hashlib
from datetime import datetime, timezone
from urllib.parse import urlencode

import pytest

pytest.importorskip('fastapi')
from fastapi.testclient import TestClient

from tfmutate.graftcode_client import GraftcodeError
from tfmutate.hosted.config import Config, Profile
from tfmutate.hosted.github import Identity, Repository
from tfmutate.hosted.jobs import Conflict, Journal, Supervisor, _progress
from tfmutate.hosted.web import create_app


ORIGIN = 'https://localhost'
REPO = Repository(999999999999999999, 'example/terraform-fixture', True)
UNREVIEWED = Repository(REPO.id - 1, 'example/not-enrolled', True)
PROFILE = Profile(REPO.id, 'a' * 40, 'repo-fixture', 'Reviewed fixture', 14400)
REMOTE_ID = 'b' * 32
CSV = 'record,decision\nfixture,killed_assert\n'


class TestGitHub:
    __test__ = False
    access = {'alpha': {REPO.id: REPO, UNREVIEWED.id: UNREVIEWED}, 'beta': {REPO.id: REPO}}

    def authorize(self, state, verifier):
        assert len(verifier) >= 43
        return 'https://github.com/login/oauth/authorize?' + urlencode({'state': state})

    def login(self, code, verifier):
        return Identity(1 if code == 'alpha' else 2, code, code, 3600)

    def repositories(self, token):
        return self.access[token]


class Gateway:
    def __init__(self):
        self.started = []
        self.completed = False
        self.fail_once = False
        self.identity = str(REPO.id)
        self.cancelled = False

    def connect(self):
        pass

    def close(self):
        pass

    def start(self, request_id, preset):
        assert preset == PROFILE.preset
        self.started.append(request_id)
        if self.fail_once:
            self.fail_once = False
            raise GraftcodeError('gateway_unavailable')
        return self.status(REMOTE_ID)

    def status(self, identifier):
        assert identifier == REMOTE_ID
        state = 'cancelled' if self.cancelled else 'completed' if self.completed else 'running'
        return {'job_id': REMOTE_ID, 'preset': PROFILE.preset, 'state': state,
                'source': {'github_repository_id': self.identity, 'commit_sha': PROFILE.revision, 'engine': 'terraform'}}

    def cancel(self, identifier):
        self.cancelled = True
        return self.status(identifier)

    def result(self, identifier):
        return {**self.status(identifier), 'csv': CSV, 'csv_redacted': True, 'summary': {'overall': {'assertion_score': 1.0}},
                'csv_sha256': hashlib.sha256(CSV.encode()).hexdigest()}


def sign_in(client, code):
    start = client.get('/auth/github', follow_redirects=False)
    assert start.status_code == 303 and 'HttpOnly' in start.headers['set-cookie'] and 'Secure' in start.headers['set-cookie']
    state = client.cookies['__Host-oasis-state']
    callback = '/auth/github/callback?' + urlencode({'state': state, 'code': code})
    reply = client.get(callback, follow_redirects=False)
    assert reply.headers['location'] == '/workspace'
    assert client.cookies['__Host-oasis-session']
    assert client.get(callback, follow_redirects=False).headers['location'] == '/workspace?signin=expired'


def test_github_connection_and_runs_only_belong_to_the_authenticated_user(tmp_path):
    github, gateway = TestGitHub(), Gateway()
    config = Config(ORIGIN, tmp_path, 'oasis-test', 'Iv1testexample', tmp_path / 'secret',
                    'http://127.0.0.1:1/mcp', tmp_path / 'token', (PROFILE,))
    app = create_app(config, github=github, gateway_factory=lambda: gateway)
    alpha, beta = TestClient(app, base_url=ORIGIN), TestClient(app, base_url=ORIGIN)
    assert alpha.get('/api/hosted/runs').status_code == 401
    sign_in(alpha, 'alpha')
    sign_in(beta, 'beta')
    headers = {'Origin': ORIGIN}
    connection = {'repository_id': str(REPO.id)}
    assert alpha.post('/api/hosted/connect', json=connection).status_code == 403
    assert alpha.post('/api/hosted/connect', headers=headers, json=connection).json() == {'connected': str(REPO.id)}
    alpha_repos = {repo['id']: repo for repo in alpha.get('/api/hosted/repositories').json()['repositories']}
    assert alpha_repos[str(REPO.id)]['connected']
    assert not beta.get('/api/hosted/repositories').json()['repositories'][0]['connected']
    review = {'repository_id': str(UNREVIEWED.id)}
    assert alpha.post('/api/hosted/runner-requests', headers=headers, json=review).status_code == 409
    assert alpha.post('/api/hosted/connect', headers=headers, json=review).status_code == 200
    for _ in range(2):
        assert alpha.post('/api/hosted/runner-requests', headers=headers, json=review).status_code == 202
    assert Journal(tmp_path).pending_runner_reviews({REPO.id})[0]['repository_id'] == str(UNREVIEWED.id)
    assert len(Journal(tmp_path).pending_runner_reviews({REPO.id})) == 1
    payload = {'preset': PROFILE.preset, 'client_id': 'c' * 32}
    reply = alpha.post('/api/hosted/runs', headers=headers, json=payload)
    assert reply.status_code == 202
    run = reply.json()
    assert run['state'] == 'queued'
    assert alpha.post('/api/hosted/runs', headers=headers, json=payload).json()['id'] == run['id']
    assert beta.get('/api/hosted/runs').json()['runs'] == []
    assert beta.post(f"/api/hosted/runs/{run['id']}/cancel", headers=headers).status_code == 404
    assert alpha.post('/auth/logout', headers=headers).status_code == 204
    assert alpha.get('/api/hosted/runs').status_code == 401


def seeded_journal(tmp_path):
    journal = Journal(tmp_path)
    journal.account(Identity(1, 'alpha', 'secret', 3600))
    journal.connect(1, REPO.id)
    job = journal.submit(1, REPO, PROFILE, 'd' * 32)
    return journal, job


def test_supervisor_reuses_the_gateway_request_after_loss_and_verifies_readback(tmp_path):
    journal, job = seeded_journal(tmp_path)
    gateway = Gateway()
    gateway.fail_once = True
    Supervisor(journal, lambda: gateway, {PROFILE.preset: PROFILE}).tick()
    assert journal.list_runs(1)[0]['state'] == 'dispatching'
    reopened = Journal(tmp_path)
    supervisor = Supervisor(reopened, lambda: gateway, {PROFILE.preset: PROFILE})
    supervisor.tick()
    assert gateway.started == [job['id'], job['id']]
    assert reopened.list_runs(1)[0]['state'] == 'running'
    gateway.completed = True
    supervisor.tick()
    assert reopened.list_runs(1)[0]['state'] == 'completed'
    assert reopened.export(1, job['id'])['csv'] == CSV
    with reopened.db() as db:
        db.execute("UPDATE run SET result=replace(result, 'killed_assert', 'survived') WHERE id=?", (job['id'],))
    with pytest.raises(Conflict, match='artifact_integrity'):
        reopened.export(1, job['id'])


def test_wrong_worker_provenance_withholds_completion(tmp_path):
    journal, job = seeded_journal(tmp_path)
    gateway = Gateway()
    gateway.completed, gateway.identity = True, '123'
    Supervisor(journal, lambda: gateway, {PROFILE.preset: PROFILE}).tick()
    saved, = journal.list_runs(1)
    assert (saved['id'], saved['state'], saved['problem'], saved['has_result']) == (
        job['id'], 'failed', 'worker_identity_mismatch', False)


def test_eta_requires_measured_and_recent_progress():
    sample = {'phase': 'mutating', 'completed': 3, 'total': 10, 'eta_seconds': 95, 'eta_samples': 3,
              'eta_scope': 'module_mutations', 'updated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}
    assert _progress({'progress': sample})['eta_seconds'] == 95
    assert 'eta_seconds' not in _progress({'progress': {**sample, 'eta_samples': 2}})
    assert 'eta_seconds' not in _progress({'progress': {**sample, 'updated_at': '2001-01-01T00:00:00Z'}})
    job = {**sample, 'modules_completed': 3, 'modules_total': 8, 'job_eta_samples': 3, 'job_eta_seconds': 3600}
    assert _progress({'progress': job})['job_eta_seconds'] == 3600
    assert 'job_eta_seconds' not in _progress({'progress': {**job, 'job_eta_samples': 2}})
