"""Deployment-owned settings for the Oasis web workspace."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..graftcode_client import GraftcodeClient, read_token
from ..gui.store import safe_path

IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
REPO_PRESET = re.compile(r'repo-[a-z0-9][a-z0-9-]{0,43}\Z')
REVISION = re.compile(r'[0-9a-f]{40}\Z')
REPOSITORY_ID = re.compile(r'[1-9][0-9]{0,18}\Z')


def repository_id(value: object) -> int:
    if not isinstance(value, str) or not REPOSITORY_ID.fullmatch(value) or int(value) >= 2**63:
        raise ValueError('invalid repository ID')
    return int(value)


def read_private(path: Path, limit: int) -> str:
    fd = os.open(safe_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError('configuration files must be private and owned by the service user')
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError('configuration file is too large')
    return value.decode()


def web_origin(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname
    if not host or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError('origin must contain only the scheme, host and optional port')
    if parsed.netloc not in {host, f'{host}:{parsed.port}'}:
        raise ValueError('origin must use a canonical DNS name or an IPv4 address')
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', host):
        raise ValueError('invalid origin hostname')
    if parsed.scheme == 'https':
        return value
    if parsed.scheme == 'http' and (host == 'localhost' or ipaddress.ip_address(host).is_loopback):
        return value
    raise ValueError('HTTPS is required for the hosted origin')


@dataclass(frozen=True)
class Profile:
    repository_id: int
    revision: str
    preset: str
    name: str
    budget_seconds: int

    @classmethod
    def parse(cls, raw: dict) -> Profile:
        if not isinstance(raw, dict) or raw.keys() != set(cls.__dataclass_fields__):
            raise ValueError('invalid runner profile fields')
        profile = cls(**{**raw, 'repository_id': repository_id(raw['repository_id'])})
        if (not isinstance(profile.revision, str) or not REVISION.fullmatch(profile.revision)
                or not isinstance(profile.preset, str) or not REPO_PRESET.fullmatch(profile.preset)
                or not isinstance(profile.name, str) or not 1 <= len(profile.name.strip()) <= 80
                or type(profile.budget_seconds) is not int or not 1 <= profile.budget_seconds <= 14400):
            raise ValueError('invalid runner profile')
        return profile


@dataclass(frozen=True)
class Config:
    origin: str
    data_dir: Path
    github_app: str
    github_client_id: str
    github_secret_file: Path
    gateway_endpoint: str
    gateway_token_file: Path
    profiles: tuple[Profile, ...]

    @property
    def secure(self) -> bool:
        return self.origin.startswith('https://')

    def github_secret(self) -> str:
        secret = read_private(self.github_secret_file, 512).removesuffix('\n')
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,160}', secret):
            raise ValueError('invalid GitHub App client secret')
        return secret

    def gateway(self) -> GraftcodeClient:
        return GraftcodeClient(self.gateway_endpoint, read_token(self.gateway_token_file), timeout=5)

    @classmethod
    def load(cls, path: Path) -> Config:
        raw = json.loads(read_private(path, 65536))
        if not isinstance(raw, dict) or raw.keys() != set(cls.__dataclass_fields__):
            raise ValueError('invalid hosted configuration fields')
        if any(not isinstance(value, str) for key, value in raw.items() if key != 'profiles'):
            raise ValueError('invalid hosted configuration values')
        if not IDENTIFIER.fullmatch(raw['github_app']) or not re.fullmatch(r'[A-Za-z0-9]{12,80}', raw['github_client_id']):
            raise ValueError('invalid GitHub App identity')
        settings = {**raw, 'origin': web_origin(raw['origin'])}
        for field in ('data_dir', 'github_secret_file', 'gateway_token_file'):
            settings[field] = Path(raw[field])
            if not settings[field].is_absolute():
                raise ValueError(f'{field} must be absolute')
        if not isinstance(raw['profiles'], list) or len(raw['profiles']) > 32:
            raise ValueError('configure at most 32 reviewed runner profiles')
        profiles = tuple(Profile.parse(item) for item in raw['profiles'])
        if len({profile.preset for profile in profiles}) != len(profiles):
            raise ValueError('runner profile identifiers must be unique')
        config = cls(**{**settings, 'profiles': profiles})
        config.github_secret()
        config.gateway().close()
        return config
