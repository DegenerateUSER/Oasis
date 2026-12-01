"""Hosted ETA uses only actual same-module samples and expires when stale."""
from datetime import datetime, timedelta, timezone

from tfmutate.hosted_progress import HostedProgress, public_progress


def test_estimate_requires_three_real_samples_and_is_scoped_to_current_module():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    events = []
    progress = HostedProgress(events.append, clock=lambda: now)
    progress.update({'phase': 'discovering', 'modules_total': 2, 'modules_completed': 0})
    progress.update({'phase': 'initializing', 'completed': 0, 'total': None})
    progress.update({'phase': 'mutating', 'completed': 0, 'total': 8})
    progress.update({'completed': 1, 'sample_seconds': 2.0})
    progress.update({'completed': 2})  # Static exclusion is not a timing sample.
    progress.update({'completed': 3, 'sample_seconds': 5.0})
    assert public_progress(events[-1], 'running', now=now)['eta_seconds'] is None
    progress.update({'completed': 4, 'sample_seconds': 3.0})
    progress.command_finished()
    view = public_progress(events[-1], 'running', now=now)
    assert view == {'phase': 'mutating', 'modules_completed': 0, 'modules_total': 2,
                    'completed': 4, 'total': 8, 'completed_commands': 1,
                    'eta_seconds': 12, 'eta_scope': 'module_mutations', 'eta_samples': 3,
                    'job_eta_seconds': None, 'job_eta_samples': None,
                    'updated_at': '2026-01-01T00:00:00Z'}
    assert events[0]['completed'] == 0  # Persisted snapshots never mutate in place.
    assert public_progress(events[-1], 'running', now=now + timedelta(seconds=301))['eta_seconds'] is None
    assert public_progress(events[-1], 'running', now=now - timedelta(seconds=1))['eta_seconds'] is None
    assert public_progress(events[-1], 'cancelling', now=now)['eta_seconds'] is None
    assert public_progress(events[-1], 'interrupted', now=now)['phase'] == 'interrupted'
    progress.update({'phase': 'initializing', 'modules_completed': 1, 'completed': 0, 'total': None})
    progress.update({'phase': 'mutating', 'total': 4, 'completed': 0})
    assert public_progress(events[-1], 'running', now=now)['eta_samples'] == 0


def test_bad_or_non_mutation_samples_do_not_create_an_eta_or_leak_private_keys():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    events = []
    progress = HostedProgress(events.append, clock=lambda: now)
    progress.update({'phase': 'baseline', 'total': None, 'sample_seconds': 1.0})
    progress.update({'phase': 'mutating', 'total': 5, 'completed': 0})
    for index, invalid in enumerate((True, float('nan'), -4, 0), start=1):
        progress.update({'completed': index, 'sample_seconds': invalid})
    view = public_progress({**events[-1], 'error': '/private/host/path'}, 'running', now=now)
    assert view['eta_samples'] == 0 and view['eta_seconds'] is None and 'error' not in view
    assert public_progress(None, 'queued', now=now)['updated_at'] is None


def test_whole_testing_eta_requires_comparable_completed_modules():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    events = []
    progress = HostedProgress(events.append, clock=lambda: now)
    progress.update({'phase': 'discovering', 'modules_total': 6})
    for count, sample in enumerate(([10., 3], [12., 4], [11., 3]), 1):
        progress.update({'phase': 'initializing'})
        progress.update({'phase': 'mutating', 'modules_completed': count, 'module_sample': sample})
        if count < 3:
            assert public_progress(events[-1], 'running', now=now)['job_eta_seconds'] is None
    progress.update({'phase': 'initializing'})
    view = public_progress(events[-1], 'running', now=now)
    assert view['job_eta_samples'] == 3 and view['job_eta_seconds'] == 33
    assert view['eta_seconds'] is None
    assert public_progress(events[-1], 'running', now=now + timedelta(seconds=23))['job_eta_seconds'] is None
    assert public_progress(events[-1], 'cancelling', now=now)['job_eta_seconds'] is None
    assert public_progress(events[-1], 'completed', now=now)['job_eta_samples'] is None
    progress.update({'phase': 'mutating', 'modules_completed': 4, 'module_sample': [45., 12]})
    assert public_progress(events[-1], 'running', now=now)['job_eta_seconds'] is None
    progress.update({'phase': 'baseline', 'modules_completed': 5, 'module_sample': None})
    assert public_progress(events[-1], 'running', now=now)['job_eta_samples'] is None
