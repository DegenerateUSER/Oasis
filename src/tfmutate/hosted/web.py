"""Hosted entry point. Authentication and dispatch are scoped to an approved GitHub App."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import Config, REPO_PRESET, repository_id
from .github import GitHub, GitHubError, Identity, Repository
from .jobs import Conflict, ID, Journal, Supervisor

STATIC = Path(__file__).resolve().parents[1] / 'gui' / 'static'
POLICY = ("default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
          "form-action 'self'; img-src 'self' data:")


@dataclass
class Session:
    user: Identity
    expires: float
    checked: float = 0
    repositories: dict[int, Repository] | None = None
    repository_lock: threading.Lock = field(default_factory=threading.Lock)


class Sessions:
    """Browser sessions hold expiring GitHub tokens only in process memory."""

    def __init__(self):
        self.pending: dict[str, tuple[str, float]] = {}
        self.sessions: dict[str, Session] = {}
        self.mutex = threading.Lock()

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode('utf-8')).hexdigest()

    def begin(self) -> tuple[str, str]:
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        now = time.monotonic()
        with self.mutex:
            self.pending = {key: item for key, item in self.pending.items() if item[1] > now}
            if len(self.pending) >= 256:
                raise HTTPException(429, 'Sign-in is busy. Please wait and retry.')
            self.pending[self._digest(state)] = (verifier, now + 300)
        return state, verifier

    def consume(self, cookie: str, state: str) -> str | None:
        if len(cookie) != 43 or len(state) != 43 or not hmac.compare_digest(cookie.encode(), state.encode()):
            return None
        with self.mutex:
            item = self.pending.pop(self._digest(state), None)
        return item[0] if item is not None and item[1] > time.monotonic() else None

    def issue(self, user: Identity) -> tuple[str, int]:
        token, now = secrets.token_urlsafe(32), time.monotonic()
        lifetime = min(28800, user.expires_in)
        with self.mutex:
            self.sessions = {key: item for key, item in self.sessions.items() if item.expires > now}
            if len(self.sessions) >= 512:
                raise HTTPException(429, 'Sign-in is busy. Please wait and retry.')
            self.sessions[self._digest(token)] = Session(user, now + lifetime)
        return token, lifetime

    def get(self, token: str) -> Session | None:
        if len(token) != 43:
            return None
        key = self._digest(token)
        with self.mutex:
            item = self.sessions.get(key)
            if item is not None and item.expires <= time.monotonic():
                self.sessions.pop(key)
                return None
            return item

    def logout(self, token: str) -> None:
        if len(token) == 43:
            with self.mutex:
                self.sessions.pop(self._digest(token), None)


async def body(request: Request, fields: set[str]) -> dict:
    length = request.headers.get('Content-Length', '')
    if not length.isascii() or not length.isdecimal() or len(length) > 5 or not 0 < int(length) <= 4096:
        raise HTTPException(413, 'Request content is too large or missing.')
    if request.headers.get('Content-Type', '').split(';', 1)[0] != 'application/json':
        raise HTTPException(415, 'JSON is required.')
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            raise HTTPException(413, 'Request content is too large.')
        data.extend(chunk)
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise HTTPException(400, 'Invalid JSON.') from None
    if not isinstance(value, dict) or value.keys() != fields:
        raise HTTPException(400, 'Unexpected request fields.')
    return value


def create_app(config: Config, *, github=None, gateway_factory=None, static_dir: Path = STATIC) -> FastAPI:
    journal = Journal(config.data_dir)
    gateway_factory = config.gateway if gateway_factory is None else gateway_factory
    profiles = {item.preset: item for item in config.profiles}
    supervisor = Supervisor(journal, gateway_factory, profiles)
    browser = Sessions()
    github = GitHub(config.github_client_id, config.github_secret(),
                    config.origin + '/auth/github/callback') if github is None else github
    app_prefix = '__Host-' if config.secure else ''
    auth_cookie, state_cookie = (app_prefix + 'oasis-session', app_prefix + 'oasis-state')
    cookie_options = {'httponly': True, 'secure': config.secure, 'samesite': 'lax', 'path': '/'}
    assets = static_dir / 'assets'

    @asynccontextmanager
    async def lifespan(app):
        with journal.acquire():
            supervisor.start()
            try:
                yield
            finally:
                supervisor.close()

    app = FastAPI(title='Oasis Workspace', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(config.origin).hostname], www_redirect=False)
    if assets.is_dir():
        app.mount('/assets', StaticFiles(directory=assets), name='assets')

    @app.middleware('http')
    async def browser_boundary(request: Request, call_next):
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and request.headers.get('origin') != config.origin:
            return JSONResponse({'detail': 'Use the Oasis workspace to submit this action.'}, status_code=403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = POLICY
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        if config.secure:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000'
        return response

    @app.exception_handler(Conflict)
    async def conflict_response(_request, error):
        return JSONResponse({'detail': str(error)}, status_code=409)

    @app.exception_handler(KeyError)
    async def missing_resource(_request, _error):
        return JSONResponse({'detail': 'Run not found.'}, status_code=404)

    @app.exception_handler(sqlite3.Error)
    async def journal_unavailable(_request, _error):
        return JSONResponse({'detail': 'The workspace journal is unavailable.'}, status_code=503)

    @app.exception_handler(GitHubError)
    async def github_response(request, error):
        code = str(error)
        if code == 'authorization_required':
            browser.logout(request.cookies.get(auth_cookie, ''))
        status = 401 if code == 'authorization_required' else 429 if code == 'rate_limited' else 503
        return JSONResponse({'detail': code}, status_code=status)

    def session(request: Request) -> Session:
        user = browser.get(request.cookies.get(auth_cookie, ''))
        if user is None:
            raise HTTPException(401, 'Sign in with GitHub to continue.')
        return user

    def repositories(session: Session, *, refresh=False) -> dict[int, Repository]:
        with session.repository_lock:
            if refresh or session.repositories is None or session.checked + 60 < time.monotonic():
                session.repositories = github.repositories(session.user.access_token)
                session.checked = time.monotonic()
            return session.repositories

    @app.get('/', include_in_schema=False)
    def home():
        return RedirectResponse('/workspace', status_code=303)

    @app.get('/workspace', include_in_schema=False)
    def workspace():
        index = static_dir / 'index.html'
        if not index.is_file() or not assets.is_dir():
            raise HTTPException(503, 'The Oasis workspace assets must be built before starting.')
        return FileResponse(index, media_type='text/html')

    @app.get('/healthz')
    def health():
        return {'status': 'live'}

    @app.get('/readyz')
    def ready():
        ok = supervisor.ready and (static_dir / 'index.html').is_file() and assets.is_dir()
        return JSONResponse({'status': 'ready' if ok else 'unavailable'}, status_code=200 if ok else 503)

    @app.get('/auth/github')
    def login():
        state, verifier = browser.begin()
        response = RedirectResponse(github.authorize(state, verifier), status_code=303)
        response.set_cookie(state_cookie, state, max_age=300, **cookie_options)
        return response

    @app.get('/auth/github/callback')
    def callback(request: Request, state: str = '', code: str = ''):
        verifier = browser.consume(request.cookies.get(state_cookie, ''), state)
        response = RedirectResponse('/workspace?signin=expired', status_code=303)
        if verifier and re.fullmatch(r'[A-Za-z0-9_.-]{1,256}', code):
            try:
                user = github.login(code, verifier)
                journal.account(user)
                token, lifetime = browser.issue(user)
            except GitHubError:
                response = RedirectResponse('/workspace?signin=github', status_code=303)
            else:
                browser.logout(request.cookies.get(auth_cookie, ''))
                response = RedirectResponse('/workspace', status_code=303)
                response.set_cookie(auth_cookie, token, max_age=lifetime, **cookie_options)
        response.delete_cookie(state_cookie, **cookie_options)
        return response

    @app.post('/auth/logout')
    def logout(request: Request):
        browser.logout(request.cookies.get(auth_cookie, ''))
        response = Response(status_code=204)
        response.delete_cookie(auth_cookie, **cookie_options)
        return response

    @app.get('/api/hosted/session')
    def bootstrap(request: Request):
        auth = browser.get(request.cookies.get(auth_cookie, ''))
        return {'user': {'login': auth.user.login} if auth else None, 'gateway_ready': supervisor.ready,
                'install_url': f'https://github.com/apps/{config.github_app}/installations/new'}

    @app.get('/api/hosted/repositories')
    def find_repositories(request: Request, refresh: bool = False):
        auth = session(request)
        connected = journal.connections(auth.user.id)
        requested = journal.runner_requests(auth.user.id)
        available = repositories(auth, refresh=refresh)
        return {'repositories': [
            {'id': str(repo.id), 'name': repo.name, 'private': repo.private, 'connected': repo.id in connected,
             'review_requested': repo.id in requested,
             'profiles': [{'preset': profile.preset, 'revision': profile.revision, 'name': profile.name,
                           'budget_seconds': profile.budget_seconds}
                          for profile in profiles.values() if profile.repository_id == repo.id]}
            for repo in sorted(available.values(), key=lambda item: item.name.casefold())
        ]}

    @app.post('/api/hosted/connect')
    async def connect(request: Request):
        auth = session(request)
        data = await body(request, {'repository_id'})
        try:
            identifier = repository_id(data['repository_id'])
        except ValueError:
            raise HTTPException(400, 'Invalid repository ID.') from None
        available = await run_in_threadpool(repositories, auth, refresh=True)
        if identifier not in available:
            raise HTTPException(404, 'Repository access could not be confirmed with GitHub.')
        await run_in_threadpool(journal.connect, auth.user.id, identifier)
        return {'connected': str(identifier)}

    @app.post('/api/hosted/runner-requests', status_code=202)
    async def request_runner(request: Request):
        auth = session(request)
        data = await body(request, {'repository_id'})
        try:
            identifier = repository_id(data['repository_id'])
        except ValueError:
            raise HTTPException(400, 'Invalid repository ID.') from None
        available = await run_in_threadpool(repositories, auth, refresh=True)
        if identifier not in available:
            raise HTTPException(404, 'Repository access could not be confirmed with GitHub.')
        if any(profile.repository_id == identifier for profile in profiles.values()):
            raise HTTPException(409, 'This repository has an approved runner profile.')
        await run_in_threadpool(journal.request_runner, auth.user.id, available[identifier])
        return {'repository_id': str(identifier), 'status': 'requested'}

    @app.get('/api/hosted/runs')
    def runs(request: Request):
        auth = session(request)
        available = repositories(auth)
        return {'runs': [job for job in journal.list_runs(auth.user.id) if int(job['repository_id']) in available],
                'gateway_ready': supervisor.ready, 'poll_seconds': ceil(supervisor.interval * 2)}

    @app.post('/api/hosted/runs', status_code=202)
    async def submit(request: Request):
        auth = session(request)
        data = await body(request, {'preset', 'client_id'})
        preset, client_id = data['preset'], data['client_id']
        if (not isinstance(preset, str) or not REPO_PRESET.fullmatch(preset)
                or not isinstance(client_id, str) or not ID.fullmatch(client_id)):
            raise HTTPException(400, 'Invalid runner profile or request ID.')
        profile = profiles.get(preset)
        available = await run_in_threadpool(repositories, auth, refresh=True)
        if profile is None or profile.repository_id not in available:
            raise HTTPException(404, 'Runner profile is unavailable for this account.')
        return await run_in_threadpool(journal.submit, auth.user.id, available[profile.repository_id], profile, client_id)

    @app.post('/api/hosted/runs/{run_id}/cancel')
    async def cancel(request: Request, run_id: str):
        return journal.cancel(session(request).user.id, run_id)

    def result(request: Request, run_id: str) -> dict:
        auth = session(request)
        artifact = journal.export(auth.user.id, run_id)
        if artifact['repository_id'] not in repositories(auth, refresh=True):
            raise KeyError('unknown_run')
        return artifact

    @app.get('/api/hosted/runs/{run_id}/result')
    def read_result(request: Request, run_id: str):
        artifact = result(request, run_id)
        return {key: value for key, value in artifact.items() if key != 'csv'}

    @app.get('/api/hosted/runs/{run_id}/csv')
    def csv(request: Request, run_id: str):
        artifact = result(request, run_id)
        return Response(content=artifact['csv'], media_type='text/csv', headers={
            'Content-Disposition': f'attachment; filename="oasis-{run_id}.csv"',
            'X-Content-SHA256': artifact['csv_sha256'],
        })

    return app


def main():
    import uvicorn
    parser = argparse.ArgumentParser(description='Start the Oasis web workspace behind a TLS proxy')
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--port', default=8765, type=int)
    parser.add_argument('--list-runner-requests', action='store_true', help='List pending reviews as the deployment administrator')
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('--port must be from 1024 to 65535')
    try:
        config = Config.load(args.config)
        if args.list_runner_requests:
            approved = {profile.repository_id for profile in config.profiles}
            print(json.dumps(Journal(config.data_dir).pending_runner_reviews(approved), indent=2))
            return
        app = create_app(config)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(2, f'Oasis could not load its deployment ({type(error).__name__}). Check the hosted configuration.\n')
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False, proxy_headers=False,
                timeout_graceful_shutdown=30)
