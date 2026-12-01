"""Verified, redacted result publication for the opt-in hosted worker."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import stat
from pathlib import Path

from .gui.store import DatasetStore, parse_csv, read_bytes, safe_path, write_json
from .metrics import SCORED_STATUSES
from .mutators import CATALOG, CATALOG_VERSION
from .reporter import CSV_COLUMNS, summary_data
from .runner import PINNED_VERSIONS

_CSV = 'results.csv'
_SUMMARY = 'results.summary.json'
_MAX_MANIFEST = 4 * 1024 * 1024
_MAX_EVIDENCE = 64 * 1024 * 1024
_LIMITS = {_CSV: 2 * 1024 * 1024, _SUMMARY: 512 * 1024}
_RAW = re.compile(r'results\.raw/module-[0-9]{4}/(?:[0-9]{4}\.log|provider-lock\.hcl|events\.json)')
_SHA = re.compile(r'[a-f0-9]{64}')
_SEGMENT = re.compile(r'[A-Za-z0-9_.-]{1,128}')
_REASONS = {'n/a', 'attribute_asserted_survived', 'unknown', 'weak_assertion',
            'plan_only_no_assert', 'no_coverage'}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _relative(value: str) -> bool:
    return value == '.' or (len(value) <= 240 and all(
        _SEGMENT.fullmatch(part) and part not in {'.', '..'} and not part.startswith(('-', '+'))
        for part in value.split('/')))


def _redacted(preset: str, rows: list[dict], profile: dict) -> str:
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS, lineterminator='\n')
    writer.writeheader()
    scored = mutants = 0
    for row in rows:
        if row.keys() != set(CSV_COLUMNS) or row['catalog_version'] != CATALOG_VERSION:
            raise ValueError('unexpected report schema')
        status, record = row['test_status'], row['record_type']
        file, module = row['file_mutated'], row['module_dir']
        if not (_relative(file) and _relative(module)):
            raise ValueError('invalid report location')
        public = {key: row[key] for key in ('record_type', 'test_status', 'file_mutated', 'module_dir',
                                             'catalog_version', 'validate_status')}
        public['repo_name'] = preset
        if record == 'mutant':
            mutants += 1
            op = row['operator_id']
            if (op not in profile['operators'] or op not in CATALOG
                    or row['operator_category'] != CATALOG[op].category
                    or status not in SCORED_STATUSES | {'invalid', 'no_op', 'scope_unresolved'}
                    or row['validate_status'] not in {'valid', 'invalid', 'n/a'}
                    or row['surface'] not in CATALOG[op].surfaces
                    or not _SHA.fullmatch(row['source_sha256'])
                    or not re.fullmatch(re.escape(f'{op}@{file}:') + r'[0-9]{1,8}:[a-f0-9]{12}', row['mutant_id'])):
                raise ValueError('unexpected mutant result')
            scored += status in SCORED_STATUSES
            public.update({key: row[key] for key in ('operator_id', 'operator_category', 'surface',
                                                     'source_sha256', 'mutant_id')})
            public['survival_reason'] = row['survival_reason'] if row['survival_reason'] in _REASONS else 'n/a'
        elif (record == 'module' and status == 'no_targets'
              and row['validate_status'] == 'n/a'):
            public.update(operator_id='(module)', operator_category='n/a', mutant_id=f'({status})@{file}')
        else:
            # A baseline failure, skipped source, or timed-out/incomplete work
            # may look generically complete to the shared local engine.
            raise ValueError('hosted run contains incomplete work')
        for key in ('validate_seconds', 'test_seconds', 'total_seconds'):
            if len(row[key]) > 32 or not 0 <= float(row[key]) <= 14_400:
                raise ValueError('invalid report duration')
            public[key] = row[key]
        writer.writerow(public)
    if not 1 <= scored <= mutants <= profile['limits']['max_mutants']:
        raise ValueError('hosted run has no verifiable scored work or exceeds cap')
    return output.getvalue()


class HostedStore(DatasetStore):
    """Apply bounded reads before the shared seal/hash verifier can open files."""

    def _manifest(self, identifier: str) -> tuple[Path, Path, bytes]:
        self._path(identifier, '.json')
        artifacts = safe_path(self.root / 'jobs' / identifier / 'artifacts', self.root)
        path = artifacts / 'results.manifest.json'
        return artifacts, path, read_bytes(path, _MAX_MANIFEST)

    def _job_bundle(self, identifier: str) -> tuple[Path, Path, dict]:
        artifacts, path, data = self._manifest(identifier)
        try:
            manifest = json.loads(data)
        except RecursionError:
            raise ValueError('invalid hosted manifest') from None
        entries = manifest.get('artifacts_sha256') if isinstance(manifest, dict) else None
        if not isinstance(entries, dict) or len(entries) > 4096 or not set(_LIMITS) <= entries.keys():
            raise ValueError('invalid hosted evidence list')
        size = 0
        for name, checksum in entries.items():
            if (not isinstance(checksum, str) or not _SHA.fullmatch(checksum)
                    or (name not in _LIMITS and not _RAW.fullmatch(name))):
                raise ValueError('invalid hosted evidence entry')
            info = safe_path(artifacts / name, artifacts).stat()
            size += info.st_size
            if (not stat.S_ISREG(info.st_mode) or info.st_size > _LIMITS.get(name, 1024 * 1024)
                    or size > _MAX_EVIDENCE):
                raise ValueError('invalid or oversized hosted evidence')
        return artifacts, path, manifest

    def publish_job(self, identifier: str, name: str) -> dict:
        _, _, before = self._manifest(identifier)
        seal_path = self._path(identifier, '.seal.json')
        seal = {'sha256': _sha(before)}
        if seal_path.exists() and json.loads(read_bytes(seal_path, 128)) != seal:
            raise ValueError('hosted manifest no longer matches publication')
        dataset = super().publish_job(identifier, name)
        if dataset['provenance']['kind'] != 'verified' or self._manifest(identifier)[2] != before:
            raise ValueError('hosted manifest changed during publication')
        if not seal_path.exists():
            write_json(seal_path, seal)
        return dataset

    def read_verified_result(self, identifier: str, preset: str, profile: dict) -> tuple[str, dict]:
        artifacts, _, before = self._manifest(identifier)
        if json.loads(read_bytes(self._path(identifier, '.seal.json'), 128)) != {'sha256': _sha(before)}:
            raise ValueError('hosted manifest seal mismatch')
        try:
            dataset = self.get(identifier)
        except AttributeError:
            raise ValueError('invalid hosted dataset metadata') from None
        if dataset['provenance']['kind'] != 'verified':
            raise ValueError('unverified hosted dataset')
        manifest = json.loads(before)
        cfg = manifest['configuration']['options']
        engine, limits = profile['engine'], profile['limits']
        expected = {'target': profile['target_dir'], 'test_cmd': [engine, 'test', '-test-directory=' + profile['test_directory']],
                    'timeout': limits['timeout_seconds'], 'init_timeout': limits['init_timeout_seconds'],
                    'init_attempts': 1, 'max_mutants': limits['max_mutants'], 'operators': sorted(profile['operators']),
                    'allow_version_drift': False, 'bounded_discovery': True, 'engine_versions': {engine: PINNED_VERSIONS[engine]},
                    'plugin_cache_dir': None}
        if (manifest['source_commit'] != profile['commit_sha'] or any(cfg.get(k) != v for k, v in expected.items())
                or not 0 < cfg['budget_seconds'] <= limits['budget_seconds']):
            raise ValueError('hosted result does not match approved profile')
        modules = manifest['modules']
        if (not isinstance(modules, list) or not 1 <= len(modules) <= 32
                or any(not isinstance(module, dict) or module.get('status') != 'completed' for module in modules)):
            raise ValueError('unexpected hosted module result')
        entries = manifest['artifacts_sha256']
        if any(f'results.raw/module-{i:04d}/events.json' not in entries for i in range(len(modules))):
            raise ValueError('missing hosted module evidence')
        original = self.csv_bytes(identifier)
        report = read_bytes(artifacts / _SUMMARY, _LIMITS[_SUMMARY])
        if (_sha(original) != manifest['csv_sha256'] or _sha(report) != entries[_SUMMARY]
                or self._manifest(identifier)[2] != before):
            raise ValueError('hosted report changed during read')
        rows = parse_csv(original.decode('utf-8'))
        summary = summary_data(rows)
        if summary != json.loads(report) or summary['validation_problems']:
            raise ValueError('invalid hosted score accounting')
        return _redacted(preset, rows, profile), {'overall': summary['overall']}
