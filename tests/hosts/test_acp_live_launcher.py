"""Offline tests for the real-Claude launcher. No vendor process is started."""

import importlib.util
import os
from pathlib import Path

import pytest

_MODULE = Path(__file__).parent / "acp_live" / "run.py"
_SPEC = importlib.util.spec_from_file_location("acp_live_launcher", _MODULE)
launcher = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(launcher)


@pytest.mark.parametrize(("case", "budget"), launcher.CASE_BUDGETS.items())
def test_only_documented_prompt_budget_is_accepted(case, budget):
    command = [case, "--node", "/node", "--claude", "/claude", "--budget"]
    assert launcher._parse(command + [str(budget)]).budget == budget
    with pytest.raises(SystemExit, match="2"):
        launcher._parse(command + [str(budget + 1)])


@pytest.mark.parametrize("case", ["full", "recover"])
def test_recovery_cases_cannot_disable_persistence(case):
    command = [
        case,
        "--budget",
        str(launcher.CASE_BUDGETS[case]),
        "--node",
        "/node",
        "--claude",
        "/claude",
        "--no-persist",
    ]
    with pytest.raises(SystemExit, match="2"):
        launcher._parse(command)


def test_child_environment_is_constructed_from_an_allowlist(monkeypatch, tmp_path):
    for name in (
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "MACP_TOKEN",
        "PYTEST_ADDOPTS",
        "NODE_OPTIONS",
        "CLAUDE_CONFIG_DIR",
    ):
        monkeypatch.setenv(name, "untrusted")
    env = launcher._child_environment(
        tmp_path, tmp_path / "result.jsonl", "/node", "/entry", "/claude"
    )
    assert "untrusted" not in env.values()
    assert env["TMPDIR"] == env["MACP_ACP_LIVE_TMP"] == str(tmp_path)
    assert env["MACP_ACP_LIVE_FENCED"] == "1"


@pytest.fixture
def layout(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    root = tmp_path / ".live-12345"
    (root / "project").mkdir(parents=True)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    monkeypatch.setattr(launcher, "TREE", tmp_path)
    monkeypatch.setattr(launcher, "ARTIFACTS", artifacts)
    monkeypatch.setattr(launcher, "_home", lambda: home)
    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setenv("MACP_ACP_LIVE_FENCED", "1")
    return root, artifacts / "case.jsonl"


@pytest.mark.parametrize("persist", [False, True])
def test_fence_verifies_os_permissions(layout, monkeypatch, persist):
    root, results = layout
    bucket = launcher._bucket(root)
    positive = {root / "project"}
    if persist:
        positive |= {bucket, bucket / launcher.TRANSCRIPT_NAME}
    calls = []

    def check(operation, path):
        calls.append((operation, path))
        return path in positive

    monkeypatch.setattr(launcher, "_check_operation", lambda: check)
    launcher.require_fence(root, results, persist)
    assert ("file-write-data", launcher._home() / ".claude.json") in calls
    assert ("file-write-create", launcher._home() / "Library/Keychains/login.keychain-db") in calls
    assert ("file-write-create", bucket if not persist else bucket / "settings.json") in calls

    # A forged marker in an unfenced process supplies no defense.
    monkeypatch.setattr(launcher, "_check_operation", lambda: lambda *_: True)
    with pytest.raises(RuntimeError, match="allows writes outside"):
        launcher.require_fence(root, results, persist)


def test_persistent_bucket_rejects_symlink_collision(layout, monkeypatch):
    monkeypatch.setattr(launcher, "_check_operation", lambda: lambda *_: True)
    root, results = layout
    bucket = launcher._bucket(root)
    bucket.symlink_to(root / "missing")
    assert os.path.lexists(bucket)
    with pytest.raises(RuntimeError, match="already exists"):
        launcher.require_fence(root, results, True)


def test_profile_has_no_nonpersistent_home_grant(layout):
    root, results = layout
    profile = launcher._profile(root, results, None)
    assert "(deny file-write*)" in profile
    assert f'(subpath "{root}")' in profile
    assert f'(literal "{results}")' in profile
    assert str(launcher._home()) not in profile

    bucket = launcher._bucket(root)
    persistent_profile = launcher._profile(root, results, bucket)
    assert f'(require-all (vnode-type DIRECTORY) (literal "{bucket}"))' in persistent_profile
    assert "(vnode-type REGULAR-FILE)" in persistent_profile
    assert f'(subpath "{bucket}")' not in persistent_profile
    assert "\\.jsonl$" in persistent_profile


def test_main_dispatches_only_fenced_pytest_and_cleans_scratch(layout, monkeypatch, capsys):
    root, _ = layout
    python = launcher.TREE / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o700)
    monkeypatch.setattr(launcher, "SANDBOX_EXEC", python)
    monkeypatch.setattr(launcher, "_entry", lambda: launcher.TREE / "entry.js")
    monkeypatch.setattr(launcher, "_executable", lambda path: path)

    def run(command, *, env, **options):
        assert command[:2] == [str(python), "-p"]
        assert str(launcher._home()) not in command[2]
        assert command[3:9] == [str(python), "-B", "-m", "pytest", "-q", "-m"]
        assert command[9] == "live"
        assert command[-6:] == [
            "--acp-live",
            "--acp-live-case",
            "timeout",
            "--acp-live-budget",
            "1",
            "--no-persist",
        ]
        scratch = Path(env["MACP_ACP_LIVE_TMP"])
        result = Path(env["MACP_ACP_LIVE_RESULTS"])
        assert scratch.parent == root.parent and (scratch / "project").is_dir()
        assert result.parent == launcher.ARTIFACTS and not result.exists()
        assert options["stdin"] == launcher.subprocess.DEVNULL
        assert options["umask"] == 0o077
        assert options["stdout"] == options["stderr"] == launcher.subprocess.DEVNULL
        run.scratch = scratch
        return launcher.subprocess.CompletedProcess(command, 4, stdout="dummy private text")

    monkeypatch.setattr(launcher.subprocess, "run", run)
    status = launcher.main(
        [
            "timeout",
            "--budget",
            "1",
            "--node",
            "/node",
            "--claude",
            "/claude",
            "--no-persist",
        ]
    )
    assert status == 4
    assert not run.scratch.exists()
    output = capsys.readouterr()
    assert output.out == "ACP live pytest exited with status 4\n"
    assert output.err == ""


DARWIN_PROBE = """
import runpy
import sys
from pathlib import Path

module, root, results, home = map(Path, sys.argv[1:5])
persist = sys.argv[5] == "True"
namespace = runpy.run_path(str(module))
require_fence = namespace["require_fence"]
require_fence.__globals__.update(TREE=root.parent, ARTIFACTS=results.parent, _home=lambda: home)
require_fence(root, results, persist)

def denied(write):
    try:
        write()
    except PermissionError:
        return
    raise AssertionError("Seatbelt did not reject the attempted write")

with (root / "project" / "allowed").open("x") as handle:
    handle.write("scratch")
with results.open("x") as handle:
    handle.write("result")
denied(lambda: (results.parent / "companion.jsonl").touch())
denied(lambda: (home / ".claude.json").touch())
denied(lambda: (root.parent / "outside").touch())
bucket = require_fence.__globals__["_bucket"](root)
if persist:
    bucket.mkdir()
    with (bucket / namespace["TRANSCRIPT_NAME"]).open("x") as transcript:
        transcript.write("transcript")
    denied(lambda: (bucket / "settings.json").touch())
    denied(lambda: (bucket / "wrong.jsonl").touch())
    denied(lambda: (bucket / "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.jsonl").symlink_to(results))
else:
    denied(bucket.mkdir)
"""


@pytest.mark.skipif(launcher.sys.platform != "darwin", reason="requires Darwin Seatbelt")
@pytest.mark.parametrize("persist", [False, True])
def test_darwin_fence_enforces_actual_writes(layout, persist):
    if not launcher._check_operation()("file-write-data", Path("/private/tmp")):
        pytest.skip("nested Seatbelt profiles are unavailable under the outer write fence")
    root, results = layout
    home = launcher._home()
    bucket = launcher._bucket(root)

    command = [
        str(launcher.SANDBOX_EXEC),
        "-p",
        launcher._profile(root, results, bucket if persist else None),
        launcher.sys.executable,
        "-B",
        "-c",
        DARWIN_PROBE,
        str(_MODULE.resolve()),
        str(root),
        str(results),
        str(home),
        str(persist),
    ]
    run = launcher.subprocess.run(
        command,
        env={"MACP_ACP_LIVE_FENCED": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert results.read_text() == "result"
    assert bucket.exists() == persist
