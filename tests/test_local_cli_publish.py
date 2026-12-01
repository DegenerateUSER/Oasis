"""Publication must not replace or leave a partial completed CLI result."""
import os
from pathlib import Path

import pytest

from tfmutate import local_cli_gateway as gate
from tfmutate.local_cli_process import _latched_interrupts


def _stage(tmp_path):
    stage = tmp_path / 'private'
    output = tmp_path / 'out'
    stage.mkdir()
    output.mkdir()
    csv = stage / 'run.csv'
    raw, _, summary, manifest = gate._artifacts(csv)
    (raw / 'module-0000').mkdir(parents=True)
    (raw / 'module-0000/0000.log').write_bytes(b'evidence')
    for path in (csv, summary, manifest):
        path.write_bytes(os.fsencode(path.name))
    return csv, output / csv.name


def _publish(stage, output):
    with _latched_interrupts() as interrupted:
        gate._publish(stage, output, interrupted)


def test_publication_rolls_back_only_its_paths_and_can_retry(tmp_path, monkeypatch):
    stage, output = _stage(tmp_path)
    neighbour = output.parent / 'older.csv'
    neighbour.write_bytes(b'previous bytes')
    link = os.link
    failed = output.with_suffix('.summary.json')

    def fail_once(source, destination, **kwargs):
        if Path(destination) == failed:
            assert output.is_file() and output.with_suffix('.raw').is_dir()
            raise OSError('synthetic disk error at summary')
        return link(source, destination, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(gate.os, 'link', fail_once)
        with pytest.raises(OSError, match='synthetic disk error'):
            _publish(stage, output)
    assert not any(path.exists() for path in gate._artifacts(output))
    assert neighbour.read_bytes() == b'previous bytes'
    assert all(path.exists() for path in gate._artifacts(stage))
    _publish(stage, output)
    assert output.read_bytes() == stage.read_bytes()
    assert output.with_suffix('.raw').joinpath('module-0000/0000.log').read_bytes() == b'evidence'


def test_publication_never_replaces_output_created_by_someone_else(tmp_path, monkeypatch):
    stage, output = _stage(tmp_path)
    link = os.link
    conflict = output.with_suffix('.manifest.json')

    def conflict_at_commit(source, destination, **kwargs):
        if Path(destination) == conflict:
            conflict.write_bytes(b'other invocation')
        return link(source, destination, **kwargs)

    monkeypatch.setattr(gate.os, 'link', conflict_at_commit)
    with pytest.raises(FileExistsError):
        _publish(stage, output)
    assert conflict.read_bytes() == b'other invocation'
    assert not any(path.exists() for path in gate._artifacts(output)[:-1])
    assert all(path.exists() for path in gate._artifacts(stage))


def test_publication_leaves_prior_completed_output_untouched(tmp_path):
    stage, output = _stage(tmp_path)
    manifest = output.with_suffix('.manifest.json')
    manifest.write_bytes(b'previous manifest')
    with pytest.raises(gate.GatewayRunError, match='new --output'):
        _publish(stage, output)
    assert manifest.read_bytes() == b'previous manifest'
    assert not output.exists()
