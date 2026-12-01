"""Opt-in progress and discovery against tiny, provider-free native plans."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from itertools import groupby
from pathlib import Path

import pytest

from tfmutate import orchestrator, runner
from tfmutate.mutators import MUT_RES_002
from tfmutate.reporter import read_csv
from tfmutate.runner import Runner

SOURCE = '''variable "desired_count" {
  default = 2
}
resource "terraform_data" "example" {
  count = 2
  input = var.desired_count
}
'''


@pytest.fixture(params=["terraform", "tofu"])
def native_engine(request, monkeypatch, tmp_path):
    engine = request.param
    if shutil.which(engine) is None:
        pytest.skip(f"{engine} unavailable")
    for key in tuple(os.environ):
        if key.startswith(("TF_", "TOFU_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("CHECKPOINT_DISABLE", "1")
    monkeypatch.setenv("TF_IN_AUTOMATION", "1")
    monkeypatch.setenv("TF_CLI_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("TOFU_CLI_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("HOME", str(tmp_path))
    return engine


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, timeout=10).stdout


def _commit(repo):
    _git(repo, "init", "--template=")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Oasis Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}",
         "commit", "-qm", "synthetic provider-free tests")


def _module(directory, condition):
    directory.mkdir(parents=True)
    (directory / "main.tf").write_text(SOURCE)
    (directory / "plan.tftest.hcl").write_text(f'''run "small_plan" {{
  command = plan
  variables {{
    desired_count = 3
  }}
  assert {{
    condition = {condition}
    error_message = "instance count requirement"
  }}
}}
''')


def _run(repo, output, engine, **options):
    return orchestrator.run_repo(repo, output, test_cmd=f"{engine} test",
                                 operators=[MUT_RES_002], timeout=10, init_timeout=10,
                                 init_attempts=1, budget_seconds=60, **options)


@pytest.mark.engine_smoke
def test_native_progress_tracks_resolved_rows_and_resets_on_each_module(tmp_path, native_engine, monkeypatch):
    repo = tmp_path / "repo"
    _module(repo / "first", "length(terraform_data.example) > 0")
    _module(repo / "second", "length(terraform_data.example) == 2")
    first = repo / "first" / "main.tf"
    first.write_text(SOURCE + ''.join(
        f'resource "terraform_data" "extra_{i}" {{\n  count = 2\n}}\n' for i in range(2)
    ))
    _commit(repo)
    sources = {path: path.read_bytes() for path in repo.rglob("*.tf")}
    rows = []
    updates = []
    run_mutant = Runner.run_mutant

    def observe_row(runner, mutant):
        row = run_mutant(runner, mutant)
        rows.append(row)
        return row

    def progress(update):
        updates.append(update)
        assert all(path.read_bytes() == content for path, content in sources.items())
        if "sample_seconds" in update:
            assert update["phase"] == "mutating"
            row = rows[-1]
            assert row.test_status in {"survived", "killed_assert"}
            if row.test_status == "survived":
                assert row.survival_reason != "n/a"
            assert row.test_seconds > 0
            assert update["sample_seconds"] == pytest.approx(row.validate_seconds + row.test_seconds)

    monkeypatch.setattr(Runner, "run_mutant", observe_row)
    result = _run(repo, tmp_path / "reports", native_engine, max_mutants=6, progress=progress)
    assert result.status == "completed", result.reason
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    assert [phase for phase, _ in groupby(update["phase"] for update in updates if "phase" in update)] == [
        "discovering", "initializing", "baseline", "selecting", "mutating",
        "initializing", "baseline", "selecting", "mutating", "finalizing",
    ]
    assert [u["modules_total"] for u in updates if "modules_total" in u] == [None, 2]
    assert [u["modules_completed"] for u in updates if "modules_completed" in u] == [0, 1, 2]
    assert [u["module_sample"] for u in updates if u.get("modules_completed")] == [None, None]
    resets = [u for u in updates if u.get("phase") == "initializing"]
    assert [(u["total"], u["completed"]) for u in resets] == [(None, 0), (None, 0)]
    mutations = [u for u in updates if u.get("phase") == "mutating"]
    assert [u["total"] for u in mutations if "total" in u] == [4, 2]
    assert [(u["completed"], "sample_seconds" in u) for u in mutations] == [
        (0, False), (1, True), (2, True), (3, True), (4, False),
        (0, False), (1, True), (2, False),
    ]
    assert [row["test_status"] for row in read_csv(Path(result.csv_path))] == [
        "survived", "survived", "survived", "no_op", "killed_assert", "no_op",
    ]


@pytest.mark.engine_smoke
def test_fully_scored_module_emits_one_measured_module_sample(tmp_path, native_engine):
    repo = tmp_path / "repo"
    _module(repo, "length(terraform_data.example) == 2")
    (repo / "main.tf").write_text(SOURCE.replace("default = 2", "default = 1"))
    _commit(repo)
    updates = []
    result = _run(repo, tmp_path / "reports", native_engine, max_mutants=2,
                  progress=updates.append, bounded_discovery=True)
    assert result.status == "completed", result.reason
    assert [row["test_status"] for row in read_csv(Path(result.csv_path))] == ["killed_assert"]
    module = json.loads(Path(result.manifest_path).read_text())["modules"][0]
    mutation_seconds = next(u["sample_seconds"] for u in updates if "sample_seconds" in u)
    assert module["duration_seconds"] > mutation_seconds > 0
    assert [(u["modules_completed"], u["module_sample"]) for u in updates if "module_sample" in u] == [
        (1, [module["duration_seconds"], 1]),
    ]


@pytest.mark.engine_smoke
def test_failed_baseline_and_budget_exclusions_dont_produce_timing_samples(tmp_path, native_engine, monkeypatch):
    repo = tmp_path / "repo"
    _module(repo / "first", "length(terraform_data.example) == 3")
    _module(repo / "second", "length(terraform_data.example) > 0")
    _commit(repo)
    discover = Runner._mutants

    def select_then_expire(runner):
        mutants = discover(runner)
        runner._deadline = 0  # Expire at the selected-batch boundary without sleeps.
        return mutants

    monkeypatch.setattr(Runner, "_mutants", select_then_expire)
    updates = []
    result = _run(repo, tmp_path / "reports", native_engine, max_mutants=3,
                  progress=updates.append, bounded_discovery=True)
    assert result.status == "completed", result.reason
    assert [row["test_status"] for row in read_csv(Path(result.csv_path))] == [
        "baseline_fail", "budget_exhausted", "not_executed", "not_executed",
    ]
    assert [phase for phase, _ in groupby(update["phase"] for update in updates if "phase" in update)] == [
        "discovering", "initializing", "baseline", "initializing", "baseline", "selecting", "mutating", "finalizing",
    ]
    mutations = [u for u in updates if u.get("phase") == "mutating"]
    assert [(u["completed"], u.get("total")) for u in mutations] == [(0, 2), (2, None)]
    assert [u["modules_completed"] for u in updates if "modules_completed" in u] == [0, 1, 2]
    assert [u["module_sample"] for u in updates if u.get("modules_completed")] == [None, None]
    assert all("sample_seconds" not in u for u in updates)


@pytest.mark.engine_smoke
def test_bounded_discovery_shares_limit_across_files_without_changing_legacy(tmp_path, native_engine, monkeypatch):
    repo = tmp_path / "repo"
    first = repo / "first"
    _module(first, "length(terraform_data.example) == 2")
    _module(repo / "second", "length(terraform_data.example) == 2")
    (first / "a.tf").write_text('resource "terraform_data" "before" {\n  count = 2\n}\n')
    (first / "z.tf").write_text('resource "terraform_data" "after" {\n  count = 2\n}\n')
    _commit(repo)
    generation = []
    runner_options = []
    generate = runner.generate_mutants

    def observe_generation(path, text, operators, **kwargs):
        mutants = generate(path, text, operators, **kwargs)
        generation.append((Path(path).name, kwargs, len(mutants)))
        return mutants

    def observe_runner(**options):
        runner_options.append({key for key in options if key in {"progress", "bounded_discovery"}})
        return Runner(**options)

    monkeypatch.setattr(runner, "generate_mutants", observe_generation)
    monkeypatch.setattr(orchestrator, "Runner", observe_runner)
    updates = []
    result = _run(repo, tmp_path / "hosted", native_engine, max_mutants=2,
                  progress=updates.append, bounded_discovery=True)
    assert result.status == "completed", result.reason
    assert generation == [("a.tf", {"limit": 3}, 1), ("main.tf", {"limit": 2}, 2)]
    assert runner_options == [{"progress", "bounded_discovery"}]
    assert [u["total"] for u in updates if u.get("phase") == "mutating" and "total" in u] == [2]
    assert [u["modules_completed"] for u in updates if "modules_completed" in u] == [0, 1, 2]
    assert [u["module_sample"] for u in updates if u.get("modules_completed")] == [None, None]
    manifest = json.loads(Path(result.manifest_path).read_text())
    assert manifest["configuration"]["options"]["bounded_discovery"] is True
    assert manifest["modules"][1] == {"module_dir": "second", "status": "limit_reached", "not_run": True}
    bounded_rows = read_csv(Path(result.csv_path))
    assert [(row["record_type"], row["test_status"]) for row in bounded_rows] == [
        ("module", "limit_reached"), ("mutant", "survived"), ("mutant", "killed_assert"),
    ]

    generation.clear()
    legacy = _run(repo, tmp_path / "local", native_engine, max_mutants=2)
    assert legacy.status == "completed", legacy.reason
    assert generation == [("a.tf", {}, 1), ("main.tf", {}, 2), ("z.tf", {}, 1)]
    assert runner_options[-1] == set()
    legacy_rows = read_csv(Path(legacy.csv_path))
    assert sum(row["test_status"] == "not_executed" for row in legacy_rows) == 2
    assert [row["mutant_id"] for row in bounded_rows if row["record_type"] == "mutant"] == [
        row["mutant_id"] for row in legacy_rows if row["test_status"] in {"survived", "killed_assert"}
    ]
    assert _run(repo, tmp_path / "hosted", native_engine, max_mutants=2).status == "failed"


def test_bounded_discovery_requires_a_mutant_limit(tmp_path):
    repo = tmp_path / "repo"
    _module(repo, "length(terraform_data.example) == 2")
    _commit(repo)
    result = orchestrator.run_repo(repo, tmp_path / "out", bounded_discovery=True)
    assert result.status == "failed"
    assert "bounded discovery requires max-mutants" in result.reason
    with pytest.raises(ValueError, match="bounded discovery requires max-mutants"):
        Runner(repo, repo, bounded_discovery=True)
