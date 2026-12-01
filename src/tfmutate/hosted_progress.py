"""Small persisted progress snapshots for the opt-in hosted worker."""
from __future__ import annotations

import math
import statistics
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, TypeGuard

ACTIVE_PHASES = {'queued', 'preparing_source', 'checking', 'discovering', 'initializing',
                 'baseline', 'selecting', 'mutating', 'finalizing', 'draining', 'cleanup_blocked'}
TERMINAL_PHASES = {'completed', 'failed', 'cancelled', 'interrupted'}
_MAX_COUNTER = 1_000_000
_MAX_SAMPLES = 256
_MAX_ETA_AGE = 300
_TESTING_PHASES = {'initializing', 'baseline', 'selecting', 'mutating'}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.endswith('Z') or len(value) > 40:
        return None
    try:
        return datetime.fromisoformat(value.removesuffix('Z') + '+00:00')
    except ValueError:
        return None


def _count(value: object, fallback: int | None = None) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_COUNTER else fallback


def _sample(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 14_400


def _module_sample(value: object) -> TypeGuard[list[float | int]]:
    return (isinstance(value, list) and len(value) == 2 and _sample(value[0])
            and type(value[1]) is int and 1 <= value[1] <= _MAX_SAMPLES)


class HostedProgress:
    """Fold partial engine events and durably replace a detached snapshot per event."""

    def __init__(self, persist: Callable[[dict], None], *, clock: Callable[[], datetime] = _now):
        self._persist = persist
        self._clock = clock
        self._value: dict[str, Any] = dict(phase='queued', modules_completed=0, modules_total=None,
                                          completed=0, total=None, completed_commands=0,
                                          updated_at=None, samples=[], sample_at=None,
                                          module_samples=[], last_module_at=None, incomparable=False)

    def update(self, event: dict) -> None:
        phase = event.get('phase', self._value['phase'])
        if isinstance(phase, str) and phase in ACTIVE_PHASES | TERMINAL_PHASES:
            self._value['phase'] = phase
        if event.get('phase') == 'initializing':
            self._value.update(samples=[], sample_at=None, completed=0, total=None)
        old_completed = self._value['completed']
        old_modules = self._value['modules_completed']
        for field in ('modules_completed', 'completed', 'modules_total', 'total'):
            if field in event:
                value = event[field]
                self._value[field] = _count(value, None if field.endswith('total') else 0)
        now = _stamp(self._clock())
        sample = event.get('sample_seconds')
        if (phase == 'mutating' and self._value['completed'] > old_completed and _sample(sample)
                and len(self._value['samples']) < _MAX_SAMPLES):
            self._value['samples'].append(sample)
            self._value['sample_at'] = now
        if self._value['modules_completed'] > old_modules:
            module_sample = event.get('module_sample')
            if (self._value['modules_completed'] == old_modules + 1 and _module_sample(module_sample)
                    and len(self._value['module_samples']) < 32):
                self._value['module_samples'].append(module_sample[:])
                self._value['last_module_at'] = now
            else:
                self._value['incomparable'] = True
        self._value['updated_at'] = now
        self._persist({**self._value, 'samples': list(self._value['samples']),
                       'module_samples': [value[:] for value in self._value['module_samples']]})

    def command_finished(self) -> None:
        self._value['completed_commands'] += 1
        self.update({})


def _job_eta(value: dict, state: str, phase: str, completed: int,
             total: int | None, now: datetime) -> tuple[int | None, int | None]:
    samples, last = value.get('module_samples'), _date(value.get('last_module_at'))
    if (state != 'running' or phase not in _TESTING_PHASES or total is None or not 3 <= completed < total
            or value.get('incomparable') is not False or last is None or not isinstance(samples, list)
            or len(samples) != completed or len(samples) > 32 or not all(_module_sample(s) for s in samples)):
        return None, None
    durations, work = zip(*samples)
    median = statistics.median(durations)
    if (max(durations) > 2 * min(durations) or max(work) > 2 * min(work)
            or not 0 <= (now - last).total_seconds() <= 2 * median):
        return None, None
    return math.ceil(median * (total - completed)), len(samples)


def public_progress(value: dict | None, state: str, *, now: datetime | None = None) -> dict:
    """Expose only validated counters; never trust a persisted ETA or error text."""
    if not isinstance(value, dict):
        value = {}
    default_phase = 'queued' if state == 'queued' else 'checking'
    phase = value.get('phase')
    if state in TERMINAL_PHASES:
        phase = state
    elif not isinstance(phase, str) or phase not in ACTIVE_PHASES:
        phase = default_phase
    total = _count(value.get('total'))
    completed = _count(value.get('completed')) or 0
    modules_total = _count(value.get('modules_total'))
    modules_completed = _count(value.get('modules_completed')) or 0
    if total is not None and completed > total:
        total = None
    if modules_total is not None and modules_completed > modules_total:
        modules_total = None
    sample_at = _date(value.get('sample_at'))
    samples = value.get('samples')
    if (not isinstance(samples, list) or len(samples) > min(_MAX_SAMPLES, completed)
            or not all(_sample(sample) for sample in samples)):
        samples = []
    estimate = None
    now = now or _now()
    if (phase == 'mutating' and state == 'running' and total is not None and total > completed
            and len(samples) >= 3 and sample_at is not None
            and 0 <= (now - sample_at).total_seconds() <= _MAX_ETA_AGE):
        estimate = math.ceil(statistics.median(samples) * (total - completed))
    job_eta, module_samples = _job_eta(value, state, phase, modules_completed, modules_total, now)
    return {'phase': phase, 'modules_completed': modules_completed, 'modules_total': modules_total,
            'completed': completed, 'total': total,
            'completed_commands': _count(value.get('completed_commands'), 0),
            'eta_seconds': estimate, 'eta_scope': 'module_mutations' if estimate is not None else None,
            'eta_samples': len(samples),
            'job_eta_seconds': job_eta, 'job_eta_samples': module_samples,
            'updated_at': value['updated_at'] if _date(value.get('updated_at')) is not None else None}
