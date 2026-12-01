"""Exercise the real CLI on one provider-free repository, never the corpus."""
import csv
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tfmutate.cli import main

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'local_graftcode'


def test_nuitka_release_includes_the_hcl_scope_parser_grammar():
    workflow = FIXTURE.parents[1] / '.github/workflows/release.yml'
    step = workflow.read_text().split('- name: Compile with Nuitka\n', 1)[1]
    command = step.split('        run: |\n', 1)[1].split('        env:\n', 1)[0]
    assert '--include-package-data=hcl2:hcl2.lark' in shlex.split(command.replace('\\\n', ''))


@pytest.fixture
def real_gateway(monkeypatch):
    gateway = os.environ.get("OASIS_TEST_GRAFTCODE_GATEWAY")
    if sys.platform != "darwin" or not gateway:
        pytest.skip("set OASIS_TEST_GRAFTCODE_GATEWAY for native macOS Gateway smoke")
    monkeypatch.setenv("OASIS_GRAFTCODE_GATEWAY", gateway)


@pytest.fixture
def tiny_repo(tmp_path):
    root = tmp_path / "tiny"
    shutil.copytree(FIXTURE, root)
    for args in (["init"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "tiny"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, timeout=10)
    return root


@pytest.mark.engine_smoke
@pytest.mark.parametrize("test_directory", [".", "checks"])
def test_cli_publishes_verified_artifacts_and_resumes_identical_run(tmp_path, tiny_repo, test_directory, real_gateway):
    if not shutil.which("terraform"):
        pytest.skip("terraform unavailable")
    if test_directory != ".":
        (tiny_repo / test_directory).mkdir()
        (tiny_repo / "main.tftest.hcl").rename(tiny_repo / test_directory / "main.tftest.hcl")
        subprocess.run(["git", "-C", str(tiny_repo), "add", "."], check=True, capture_output=True, timeout=10)
        subprocess.run(["git", "-C", str(tiny_repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "custom tests"], check=True, capture_output=True, timeout=10)
    output = tmp_path / "result.csv"
    argv = ["run", str(tiny_repo), "--output", str(output), "--operator", "MUT-RES-002",
            "--timeout", "10", "--init-timeout", "10", "--init-attempts", "1",
            "--budget-seconds", "30", "--max-mutants", "1"]
    if test_directory != ".":
        argv += ["--test-cmd", f"terraform test -test-directory={test_directory}"]
    assert main(argv) == 0
    with output.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1 and rows[0]["test_status"] == "killed_assert"
    manifest = json.loads(output.with_suffix(".manifest.json").read_text())
    summary = json.loads(output.with_suffix(".summary.json").read_text())
    assert manifest["completed"] is True
    assert manifest["modules"][0]["command_events"]
    gateway = Path(os.environ["OASIS_GRAFTCODE_GATEWAY"])
    digest = hashlib.sha256()
    with gateway.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    assert manifest["configuration"]["options"]["local_graftcode"] == {
        "protocol": "oasis-cli-graftcode-v1", "gateway_sha256": digest.hexdigest(),
    }
    for artifact, expected in manifest["artifacts_sha256"].items():
        assert hashlib.sha256((output.parent / artifact).read_bytes()).hexdigest() == expected
    assert all(Path(file).is_file() for file in rows[0]["log_paths"].split(";"))
    assert summary["overall"]["scored_mutants"] == 1
    assert not summary["validation_problems"]
    before = output.read_bytes(), output.stat().st_mtime_ns
    assert main(argv) == 0
    assert (output.read_bytes(), output.stat().st_mtime_ns) == before
    changed = list(argv)
    changed[changed.index("--timeout") + 1] = "9"
    assert main(changed) != 0
    assert (output.read_bytes(), output.stat().st_mtime_ns) == before


def _fixture_args(tiny_repo, output):
    if not shutil.which('terraform'):
        pytest.skip('terraform unavailable')
    return ['run', str(tiny_repo), '-O', str(output), '--operator', 'MUT-RES-002',
            '--timeout', '10', '--init-timeout', '10', '--init-attempts', '1',
            '--budget-seconds', '30', '--max-mutants', '1']


@pytest.mark.engine_smoke
def test_cli_repeat_interrupt_during_source_check_clears_the_marker(tmp_path, tiny_repo, real_gateway, monkeypatch, capsys):
    from tfmutate import local_cli_gateway as gate

    lock = tiny_repo / '.git/oasis-cli.lock'
    output = tmp_path / 'interrupted.csv'
    source = tiny_repo / 'main.tf'
    original = source.read_bytes()
    private = []
    supervise = gate.supervise
    run = subprocess.run

    def cancel_after_dispatch(*args, **kwargs):
        supervise(*args, **kwargs)
        raise KeyboardInterrupt  # The first Ctrl+C already ended supervision.

    def second_interrupt(command, *args, **kwargs):
        if list(command[3:]) == ['status', '--porcelain', '--untracked-files=no'] and lock.stat().st_size:
            private.append(Path(lock.read_text().strip()))
            assert private[-1].is_dir()
            signal.raise_signal(signal.SIGINT)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(gate, 'supervise', cancel_after_dispatch)
    monkeypatch.setattr(subprocess, 'run', second_interrupt)
    assert main(_fixture_args(tiny_repo, output)) == 130
    assert 'no new result published' in capsys.readouterr().err
    assert lock.read_bytes() == b''
    job, = private
    assert not job.exists()
    assert source.read_bytes() == original
    assert not list(tmp_path.glob('interrupted.*'))


@pytest.mark.engine_smoke
@pytest.mark.parametrize('problem', ['interrupt', 'disk_error'])
def test_cli_completed_result_survives_post_commit_temp_cleanup(tmp_path, tiny_repo, real_gateway, monkeypatch, capfd, problem):
    output = tmp_path / 'completed.csv'
    manifest = output.with_suffix('.manifest.json')
    rmtree = shutil.rmtree
    cleanup = []

    def remove(path, *args, **kwargs):
        if Path(path).name.startswith('.oasis-graftcode-'):
            cleanup.append(Path(path))
            assert manifest.is_file()  # The atomic publication point was crossed.
            if problem == 'interrupt':
                signal.raise_signal(signal.SIGINT)
            else:
                raise OSError('synthetic temporary-directory cleanup error')
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, 'rmtree', remove)
    assert main(_fixture_args(tiny_repo, output)) == 0
    printed = capfd.readouterr()
    assert '[+] completed:' in printed.out
    assert 'no new result published' not in printed.err
    directory, = cleanup
    if problem == 'disk_error':
        assert 'synthetic temporary-directory cleanup error' in printed.err
        assert str(directory) in printed.err
        assert directory.is_dir()
    else:
        assert not directory.exists()
    assert (tiny_repo / '.git/oasis-cli.lock').read_bytes() == b''
    assert json.loads(manifest.read_text())['csv_sha256'] == hashlib.sha256(output.read_bytes()).hexdigest()


@pytest.mark.engine_smoke
def test_cli_committed_result_exits_zero_with_broken_warning_pipe(tmp_path, tiny_repo, real_gateway):
    output = tmp_path / 'completed.csv'
    script = '''
import shutil
import sys
from pathlib import Path

sys.path.insert(0, sys.argv.pop(1))
manifest = Path(sys.argv.pop(1)).with_suffix('.manifest.json')
from tfmutate.cli import main

rmtree = shutil.rmtree
def fail_after_commit(path, *args, **kwargs):
    if Path(path).name.startswith('.oasis-graftcode-'):
        assert manifest.is_file()
        raise OSError('synthetic temporary-directory cleanup error')
    return rmtree(path, *args, **kwargs)

shutil.rmtree = fail_after_commit
raise SystemExit(main(sys.argv[1:]))
'''
    args = _fixture_args(tiny_repo, output)
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, 'wb', buffering=0) as pipe:
        result = subprocess.run([sys.executable, '-I', '-c', script, str(FIXTURE.parents[1] / 'src'), str(output), *args],
                                stdout=subprocess.PIPE, stderr=pipe, text=True, timeout=50)
    manifest = json.loads(output.with_suffix('.manifest.json').read_text())
    assert manifest['completed'] and manifest['csv_sha256'] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert (tiny_repo / '.git/oasis-cli.lock').read_bytes() == b''
    assert '[+] completed:' in result.stdout
    assert result.returncode == 0


def test_cli_has_no_direct_fallback_when_gateway_is_missing(tmp_path, tiny_repo, monkeypatch, capsys):
    from tfmutate import orchestrator

    def forbidden(*args, **kwargs):
        pytest.fail("CLI called the engine without Graftcode dispatch")

    monkeypatch.setattr(orchestrator, "run_repo", forbidden)
    monkeypatch.setenv("OASIS_GRAFTCODE_GATEWAY", str(tmp_path / "not-installed"))
    output = tmp_path / "missing.csv"
    assert main(["run", str(tiny_repo), "-O", str(output)]) != 0
    assert "Graftcode" in capsys.readouterr().err
    assert not list(tmp_path.glob("missing.*"))


@pytest.mark.skipif(sys.platform != "darwin" or os.uname().machine != "arm64", reason="native macOS Gateway launcher")
def test_cli_does_not_run_engine_with_a_failing_gateway(tmp_path, tiny_repo, monkeypatch, capsys):
    from tfmutate import local_cli_gateway

    gateway = tmp_path / "failing-gg"
    gateway.write_text("#!/bin/sh\nprintf 'synthetic startup failure\\n' >&2\nexit 7\n", encoding="utf-8")
    gateway.chmod(0o700)
    # Substitute a deterministic startup failure only at the binary verification seam.
    data = gateway.read_bytes()
    monkeypatch.setattr(local_cli_gateway, '_GATEWAY_BUILD', (len(data), hashlib.sha256(data).hexdigest()))
    monkeypatch.setenv("OASIS_GRAFTCODE_GATEWAY", str(gateway))
    engine = tmp_path / "engine"
    touched = tmp_path / "engine-was-called"
    engine.write_text(f'#!/bin/sh\n: > "{touched}"\nexit 9\n', encoding="utf-8")
    engine.chmod(0o700)
    output = tmp_path / "failed.csv"
    assert main(["run", str(tiny_repo), "-O", str(output), "--test-cmd", f"'{engine}' test"]) != 0
    error = capsys.readouterr().err
    assert "Graftcode" in error and "status 7" in error and "synthetic startup failure" in error
    assert "gateway.log" not in error
    assert not touched.exists()
    assert not list(tmp_path.glob("failed.*"))


def test_cli_refuses_dirty_tree_without_discarding_edits(tmp_path, tiny_repo, real_gateway, capsys):
    source = tiny_repo / "main.tf"
    source.write_text(source.read_text() + "# user change\n")
    before = source.read_bytes()
    assert main(["run", str(tiny_repo), "--output", str(tmp_path / "dirty.csv")]) != 0
    assert "dirty tracked/index state" in capsys.readouterr().err
    assert source.read_bytes() == before


@pytest.mark.skipif(os.name != 'posix', reason='private worker launch uses POSIX descriptors')
def test_nuitka_worker_reexecutes_the_original_executable_not_extracted_python(tmp_path, monkeypatch):
    from tfmutate import local_cli_gateway

    packed = tmp_path / 'onefile oasis'
    packed.write_bytes(b'executable placeholder')
    packed.chmod(0o700)
    monkeypatch.setattr(local_cli_gateway, '__compiled__', SimpleNamespace(original_argv0=str(packed)), raising=False)
    monkeypatch.setattr(local_cli_gateway, 'sys', SimpleNamespace(executable=str(tmp_path / 'onefile_payload/python')))
    assert local_cli_gateway._worker_argv(tmp_path, 21) == [str(packed), '--_oasis-cli-worker', str(tmp_path), '21']
