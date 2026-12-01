"""Exercise staging through the real orchestrator with an offline engine stand-in."""
import json
import os
import shlex
import subprocess
from functools import partial
from pathlib import Path

import pytest

from tfmutate.mutators import MUT_RES_002
from tfmutate.orchestrator import run_repo
from tfmutate.provenance import can_resume
from tfmutate.reporter import read_csv

GATEWAY_SHA = "a" * 64


@pytest.fixture
def execution(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith(("TF_VAR_", "TF_CLI_ARGS")) or key == "TF_WORKSPACE":
            monkeypatch.delenv(key)
    repo = tmp_path / "synthetic"
    repo.mkdir()
    (repo / "main.tf").write_text('resource "terraform_data" "example" {\n  count = 2\n}\n')
    (repo / "main.tftest.hcl").write_text('run "fixture" {\n  command = plan\n}\n')
    for args in [("init", "--template="), ("add", "."),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}",
                  "commit", "-qm", "fixture")]:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=10)

    engine = tmp_path / "fixture engine"
    engine.write_text('''#!/bin/sh
set -eu
if [ "$1" = version ]; then
    printf '%s\\n' 'Terraform v0.0.1'
    exit 0
fi
printf '%s\\n' "$1" >> "$0.commands"
case "$1" in
    init|validate) printf '%s\\n' "fixture $1" ;;
    fmt) : ;;
    test) printf '%s\\n' '{"type":"test_summary","test_summary":{"status":"pass","passed":1,"failed":0,"errored":0,"skipped":0}}' ;;
    *) exit 2 ;;
esac
''')
    engine.chmod(0o700)
    return partial(run_repo, repo, tmp_path / "reports", test_cmd=shlex.join([str(engine), "test"]),
                   operators=[MUT_RES_002]), engine.with_suffix(".commands")


def _staged_run(run, stage, published, gateway_sha=GATEWAY_SHA, **kwargs):
    return run(output_csv=stage, published_csv=published, local_gateway_sha256=gateway_sha, **kwargs)


def _file_bytes(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def _promote_fixture(stage, published):
    for suffix in (".csv", ".summary.json", ".raw", ".manifest.json"):
        stage.with_suffix(suffix).rename(published.with_suffix(suffix))


def test_staged_completion_renders_published_evidence_paths(tmp_path, execution):
    run, _ = execution
    published = tmp_path / "reports" / "requested report.csv"
    stage = published.parent / ".private stage" / published.name
    result = _staged_run(run, stage, published)
    assert result.status == "completed", result.reason
    assert result.n_mutants == 1
    assert (result.csv_path, result.manifest_path, result.summary_path) == (
        str(stage), str(stage.with_suffix(".manifest.json")), str(stage.with_suffix(".summary.json")),
    )
    assert set(published.parent.iterdir()) == {stage.parent}

    manifest_path = Path(result.manifest_path)
    manifest = json.loads(manifest_path.read_text())
    assert manifest["summary_path"] == str(published.with_suffix(".summary.json").resolve())
    module, = manifest["modules"]
    stage_logs = stage.with_suffix(".raw") / "module-0000"
    published_logs = published.with_suffix(".raw").resolve() / stage_logs.name
    assert module["log_dir"] == str(published_logs)
    assert json.loads((stage_logs / "events.json").read_text()) == module
    event_logs = [Path(event["log_path"]) for event in module["command_events"]]
    assert event_logs and all(path.parent == published_logs for path in event_logs)
    assert all((stage_logs / path.name).is_file() for path in event_logs)
    row, = read_csv(stage)
    assert row["log_paths"].split(";") == [str(path) for path in event_logs[-2:]]
    assert set(manifest["artifacts_sha256"]) == {
        str(path.relative_to(stage.parent)) for path in stage.parent.rglob("*")
        if path.is_file() and path != manifest_path
    }
    assert can_resume(manifest_path, stage, manifest["signature"], verify_configuration=True)


def test_published_completion_skips_without_staging_writes(tmp_path, execution):
    run, commands = execution
    published = tmp_path / "reports" / "result.csv"
    stage = published.parent / ".first" / published.name
    first = _staged_run(run, stage, published)
    assert first.status == "completed", first.reason
    before = _file_bytes(stage.parent)
    _promote_fixture(stage, published)

    new_stage = published.parent / ".second" / published.name
    commands_before = commands.read_bytes()
    result = _staged_run(run, new_stage, published)
    assert result.status == "skipped", result.reason
    assert result.n_mutants == first.n_mutants
    assert (result.csv_path, result.manifest_path, result.summary_path) == (
        str(published), str(published.with_suffix(".manifest.json")), str(published.with_suffix(".summary.json")),
    )
    assert not new_stage.parent.exists()
    assert commands.read_bytes() == commands_before
    assert _file_bytes(published.parent) == before
    manifest = json.loads(Path(result.manifest_path).read_text())
    assert manifest["configuration"]["options"]["local_graftcode"] == {
        "protocol": "oasis-cli-graftcode-v1", "gateway_sha256": GATEWAY_SHA,
    }


@pytest.mark.parametrize("problem", [
    "direct", "different_gateway", "different_timeout", "partial", "tampered",
    "configuration_timeout", "configuration_missing", "configuration_malformed",
])
def test_nonidentical_published_artifacts_are_refused(tmp_path, execution, problem):
    run, commands = execution
    published = tmp_path / "reports" / "result.csv"
    if problem == "direct":
        first = run(output_csv=published)
        assert first.status == "completed", first.reason
        manifest = json.loads(published.with_suffix(".manifest.json").read_text())
        assert "local_graftcode" not in manifest["configuration"]["options"]
    else:
        stage = published.parent / ".first" / published.name
        first = _staged_run(run, stage, published)
        assert first.status == "completed", first.reason
        _promote_fixture(stage, published)
    if problem == "partial":
        published.with_suffix(".manifest.json").unlink()
    elif problem == "tampered":
        (published.with_suffix(".raw") / "module-0000" / "0000.log").write_bytes(b"tampered")
    elif problem.startswith("configuration_"):
        manifest_path = published.with_suffix(".manifest.json")
        manifest = json.loads(manifest_path.read_text())
        if problem == "configuration_timeout":
            manifest["configuration"]["options"]["timeout"] += 1
        elif problem == "configuration_missing":
            del manifest["configuration"]
        else:
            manifest["configuration"] = []
        manifest_path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")

    before = _file_bytes(published.parent)
    commands_before = commands.read_bytes()
    new_stage = published.parent / ".second" / published.name
    options = {"timeout": 7} if problem == "different_timeout" else {}
    gateway_sha = "b" * 64 if problem == "different_gateway" else GATEWAY_SHA
    result = _staged_run(run, new_stage, published, gateway_sha, **options)
    assert result.status == "failed", result.reason
    assert "use a new output path" in result.reason
    assert commands.read_bytes() == commands_before
    diagnostic = new_stage.parent / "synthetic.log"
    assert set(new_stage.parent.iterdir()) == {diagnostic}
    after = _file_bytes(published.parent)
    assert b"use a new output path" in after.pop(diagnostic.relative_to(published.parent))
    assert after == before


@pytest.mark.parametrize("problem", ["no_stage", "no_destination", "no_digest", "invalid_digest", "same_path", "basename"])
def test_invalid_staging_arguments_do_not_write_artifacts(tmp_path, execution, problem):
    run, commands = execution
    published = tmp_path / "reports" / "result.csv"
    stage = published.parent / ".stage" / published.name
    changes = {
        "no_stage": {"output_csv": None},
        "no_destination": {"published_csv": None},
        "no_digest": {"local_gateway_sha256": None},
        "invalid_digest": {"local_gateway_sha256": "not-a-digest"},
        "same_path": {"output_csv": published},
        "basename": {"output_csv": stage.with_name("other.csv")},
    }
    options = {"output_csv": stage, "published_csv": published, "local_gateway_sha256": GATEWAY_SHA}
    result = run(**{**options, **changes[problem]})
    assert result.status == "failed", result.reason
    assert "local CLI staging" in result.reason
    assert not commands.exists()
    assert not published.parent.exists()


@pytest.mark.parametrize("problem", ["staged_csv", "dangling_link"])
def test_staged_run_never_overwrites_existing_paths(tmp_path, execution, problem):
    run, commands = execution
    published = tmp_path / "reports" / "result.csv"
    stage = published.parent / ".stage" / published.name
    if problem == "staged_csv":
        stage.parent.mkdir(parents=True)
        stage.write_bytes(b"previous attempt")
    else:
        published.parent.mkdir()
        published.symlink_to("missing.csv")

    result = _staged_run(run, stage, published)
    assert result.status == "failed", result.reason
    assert not commands.exists()
    if problem == "staged_csv":
        assert stage.read_bytes() == b"previous attempt"
        assert not published.exists()
    else:
        assert published.readlink() == Path("missing.csv")
        assert not stage.exists()
