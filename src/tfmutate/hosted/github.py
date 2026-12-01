"""GitHub App sign-in and read-only access to repositories installed for a user."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass
from http.client import HTTPException
from urllib import error, parse, request

REPOSITORY = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+\Z')
TOKEN = re.compile(r'[A-Za-z0-9_-]{20,512}\Z')
GITHUB = 'https://github.com'
API = 'https://api.github.com'


class GitHubError(RuntimeError):
    pass


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Identity:
    id: int
    login: str
    access_token: str
    expires_in: int


@dataclass(frozen=True)
class Repository:
    id: int
    name: str
    private: bool


def positive_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


class GitHub:
    def __init__(self, client_id: str, secret: str, callback: str):
        self.client_id, self.secret, self.callback = client_id, secret, callback
        self.opener = request.build_opener(request.ProxyHandler({}), NoRedirect())

    def authorize(self, state: str, verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode('ascii')).digest()
        challenge = base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')
        return f'{GITHUB}/login/oauth/authorize?' + parse.urlencode({
            'client_id': self.client_id, 'redirect_uri': self.callback, 'state': state,
            'code_challenge': challenge, 'code_challenge_method': 'S256', 'scope': 'offline_access',
        })

    def _read(self, url: str, *, token: str | None = None, data: dict | None = None, timeout=6) -> dict:
        headers = {'Accept': 'application/json', 'User-Agent': 'Oasis-Hosted'}
        if token:
            headers.update({'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                            'X-GitHub-Api-Version': '2022-11-28'})
        body = parse.urlencode(data).encode() if data is not None else None
        try:
            with self.opener.open(request.Request(url, data=body, headers=headers), timeout=timeout) as reply:
                raw = reply.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError
            response = json.loads(raw)
        except error.HTTPError as exc:
            exhausted = exc.code == 429 or (exc.code == 403 and exc.headers.get('X-RateLimit-Remaining') == '0')
            exc.close()
            raise GitHubError('rate_limited' if exhausted else 'authorization_required' if exc.code == 401
                              else 'github_unavailable') from None
        except (OSError, ValueError, RecursionError, HTTPException):
            raise GitHubError('github_unavailable') from None
        if not isinstance(response, dict):
            raise GitHubError('github_unavailable')
        return response

    def login(self, code: str, verifier: str) -> Identity:
        response = self._read(f'{GITHUB}/login/oauth/access_token', data={
            'client_id': self.client_id, 'client_secret': self.secret, 'code': code,
            'redirect_uri': self.callback, 'code_verifier': verifier,
        })
        token, age = response.get('access_token'), response.get('expires_in')
        if (not isinstance(token, str) or not TOKEN.fullmatch(token)
                or type(age) is not int or not 0 < age <= 28800):
            raise GitHubError('authorization_required')
        user = self._read(f'{API}/user', token=token)
        login = user.get('login')
        if not positive_id(user.get('id')) or not isinstance(login, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,64}', login):
            raise GitHubError('github_unavailable')
        return Identity(user['id'], login, token, age)

    def _pages(self, path: str, token: str, key: str, deadline: float):
        for page in range(1, 11):
            remaining = deadline - time.monotonic()
            if remaining < 0.1:
                raise GitHubError('github_unavailable')
            result = self._read(f'{API}{path}?per_page=100&page={page}', token=token, timeout=min(6, remaining))
            rows = result.get(key)
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise GitHubError('github_unavailable')
            yield from rows
            if len(rows) < 100 or type(result.get('total_count')) is int and result['total_count'] <= page * 100:
                return
        raise GitHubError('selection_too_large')

    def repositories(self, token: str) -> dict[int, Repository]:
        repositories = {}
        deadline = time.monotonic() + 18
        for installation in self._pages('/user/installations', token, 'installations', deadline):
            identifier = installation.get('id')
            if not positive_id(identifier) or installation.get('suspended_at'):
                continue
            for repo in self._pages(f'/user/installations/{identifier}/repositories', token, 'repositories', deadline):
                repo_id, name, private = repo.get('id'), repo.get('full_name'), repo.get('private')
                if (positive_id(repo_id) and isinstance(name, str) and len(name) <= 200
                        and REPOSITORY.fullmatch(name) and type(private) is bool):
                    repositories[repo_id] = Repository(repo_id, name, private)
        return repositories
