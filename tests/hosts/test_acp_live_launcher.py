"""Offline tests for the ACP live launcher. No vendor process is started."""

import importlib.util
import os
from pathlib import Path

import pytest

_MODULE = Path(__file__).parent / "acp_live" / "run.py"
_SPEC = importlib.util.spec_from_file_location("acp_live_launcher", _MODULE)
launcher = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(launcher)


def _tools(case):
    provider = launcher.CASE_PROVIDERS[case]
    return [
        item for tool in launcher.PROVIDER_TOOLS[provider] for item in (f"--{tool}", f"/{tool}")
    ]


@pytest.mark.parametrize(("case", "budget"), launcher.CASE_BUDGETS.items())
def test_only_documented_prompt_budget_is_accepted(case, budget):
    command = [case, *_tools(case), "--budget"]
    assert launcher._parse(command + [str(budget)]).budget == budget
    with pytest.raises(SystemExit, match="2"):
        launcher._parse(command + [str(budget + 1)])


@pytest.mark.parametrize(
    ("case", "tools"),
    [
        ("guide", ["--node", "/node"]),
        ("guide", ["--node", "/node", "--claude", "/claude", "--kiro", "/kiro"]),
        ("kiro", ["--node", "/node", "--kiro", "/kiro"]),
        ("kiro", []),
        ("codex", ["--node", "/node", "--claude", "/claude"]),
        ("codex", ["--node", "/node"]),
        ("guide", ["--node", "/node", "--claude", "/claude", "--codex", "/codex"]),
    ],
)
def test_each_case_takes_exactly_its_provider_tools(case, tools):
    with pytest.raises(SystemExit, match="2"):
        launcher._parse([case, "--budget", "1", *tools])


@pytest.mark.parametrize("case", ["kiro", "codex"])
def test_persistence_flag_is_claude_only(case):
    with pytest.raises(SystemExit, match="2"):
        launcher._parse([case, "--budget", "1", *_tools(case), "--no-persist"])


@pytest.mark.parametrize("case", ["guide", "kiro"])
def test_outside_fence_flag_is_codex_only(case):
    with pytest.raises(SystemExit, match="2"):
        launcher._parse([case, "--budget", "1", *_tools(case), "--outside-fence"])


def test_outside_fence_flag_is_off_by_default_for_codex():
    command = ["codex", "--budget", "1", *_tools("codex")]
    assert launcher._parse(command).outside_fence is False
    assert launcher._parse([*command, "--outside-fence"]).outside_fence is True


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
    tools = {"node": "/node", "entry": "/entry", "claude": "/claude"}
    env = launcher._child_environment(tmp_path, tmp_path / "result.jsonl", "claude", tools)
    assert "untrusted" not in env.values()
    assert env["MACP_ACP_LIVE_PROVIDER"] == "claude"
    assert env["MACP_ACP_LIVE_ENTRY"] == "/entry"
    assert env["TMPDIR"] == env["MACP_ACP_LIVE_TMP"] == str(tmp_path)
    assert env["MACP_ACP_LIVE_FENCED"] == "1"
    assert "MACP_ACP_LIVE_OUTSIDE_FENCE" not in env
    outside = launcher._child_environment(tmp_path, tmp_path / "r.jsonl", "codex", {}, True)
    assert (outside["MACP_ACP_LIVE_FENCED"], outside["MACP_ACP_LIVE_OUTSIDE_FENCE"]) == ("0", "1")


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


@pytest.mark.parametrize("provider", ["kiro", "codex"])
def test_fence_requires_the_agent_tool_state_grants(layout, monkeypatch, provider):
    root, results = layout
    grants, kept = launcher.home_grants(provider)
    for path in grants:
        path.mkdir(parents=True)
    calls = []

    def check(operation, path):
        calls.append((operation, path))
        return path == root / "project" or (path in grants and operation == "file-write-data")

    monkeypatch.setattr(launcher, "_check_operation", lambda: check)
    launcher.require_fence(root, results, False, provider)
    other = launcher._home() / (".kiro/sessions" if provider == "codex" else ".codex")
    assert ("file-write-create", other) in calls
    assert all(("file-write-data", path) in calls for path in kept)
    granted = {root / "project"}
    monkeypatch.setattr(launcher, "_check_operation", lambda: lambda _, path: path in granted)
    with pytest.raises(RuntimeError, match="state folders"):
        launcher.require_fence(root, results, False, provider)


def test_fence_outside_checks_only_the_layout_for_codex(layout, monkeypatch):
    root, results = layout

    def check(*_):
        raise AssertionError("sandbox_check runs only inside the fence")

    monkeypatch.setattr(launcher, "_check_operation", lambda: check)
    monkeypatch.setenv("MACP_ACP_LIVE_FENCED", "0")
    with pytest.raises(RuntimeError, match="fenced launcher"):
        launcher.require_fence(root, results, False, "codex")
    with pytest.raises(RuntimeError, match="outside the write fence"):
        launcher.require_fence(root, results, False, "codex", outside=True)
    monkeypatch.setenv("MACP_ACP_LIVE_OUTSIDE_FENCE", "1")
    launcher.require_fence(root, results, False, "codex", outside=True)
    with pytest.raises(RuntimeError, match="outside the write fence"):
        launcher.require_fence(root, results, False, "claude", outside=True)
    with pytest.raises(RuntimeError, match="launcher layout"):
        launcher.require_fence(root, results.with_suffix(".txt"), False, "codex", outside=True)
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="fenced launcher"):
        launcher.require_fence(root, results, False, "codex", outside=True)


def test_profile_grants_tool_state_and_keeps_configuration(layout):
    root, results = layout
    profile = launcher._profile(root, results, None, "codex")
    codex = launcher._home() / ".codex"
    allow = f'(allow file-write* (subpath "{codex}"))'
    deny = f'(deny file-write* (literal "{codex / "config.toml"}"))'
    assert allow in profile and deny in profile
    assert profile.index(allow) < profile.index(deny)
    assert str(codex) not in launcher._profile(root, results, None, "kiro")
    assert str(launcher._home()) not in launcher._profile(root, results, None, "claude")


def test_codex_entry_must_match_the_pinned_package(monkeypatch, tmp_path):
    package = tmp_path / "codex-acp"
    (package / "dist").mkdir(parents=True)
    (package / "dist" / "index.js").touch()
    metadata = {
        "name": "@agentclientprotocol/codex-acp",
        "version": launcher.CODEX_VERSION,
        "bin": {"codex-acp": "dist/index.js"},
    }
    (package / "package.json").write_text(launcher.json.dumps(metadata))
    monkeypatch.setattr(launcher, "CODEX_PACKAGE", package.resolve())
    assert launcher._codex_entry() == package.resolve() / "dist" / "index.js"
    for changed in (
        {"version": "0.0.1"},
        {"name": "@zed-industries/codex-acp"},
        {"bin": {"codex-acp": "bin/codex-acp.js"}},
    ):
        (package / "package.json").write_text(launcher.json.dumps({**metadata, **changed}))
        with pytest.raises(ValueError, match="pinned package"):
            launcher._codex_entry()


def test_harness_pins_each_adapter_inside_its_shipped_tested_range():
    # The live cases must run the adapter version the shipped manifest accepts, or the
    # connector refuses it with update-needed or untested-version before any turn.
    pins = launcher.json.loads((launcher.HERE / "package.json").read_text())["dependencies"]
    providers = launcher.HERE.parents[2] / "providers"
    checked = {}
    for folder in ("claude-code", "codex"):
        manifest = launcher.json.loads((providers / folder / "provider.json").read_text())
        for tested in manifest["requires"]["versions"].values():
            checked[tested["package"]] = pins[tested["package"]]
            release = [tuple(map(int, tested[end].split("."))) for end in ("minimum", "maximum")]
            pinned = tuple(map(int, pins[tested["package"]].split(".")))
            assert release[0] <= pinned <= release[1]
    assert checked["@agentclientprotocol/codex-acp"] == launcher.CODEX_VERSION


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


def test_main_passes_only_the_case_provider_tools(layout, monkeypatch):
    python = launcher.TREE / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o700)
    monkeypatch.setattr(launcher, "SANDBOX_EXEC", python)
    monkeypatch.setattr(launcher, "_executable", lambda path: path)

    def run(command, *, env, **options):
        assert command[-4:] == ["--acp-live-case", "kiro", "--acp-live-budget", "1"]
        assert str(launcher._home() / ".kiro" / "sessions") in command[2]
        live = {name for name in env if name.startswith("MACP_ACP_LIVE_")}
        assert live == {f"MACP_ACP_LIVE_{name}" for name in ("TMP", "RESULTS", "FENCED")} | {
            "MACP_ACP_LIVE_PROVIDER",
            "MACP_ACP_LIVE_KIRO",
        }
        assert env["MACP_ACP_LIVE_PROVIDER"] == "kiro"
        return launcher.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(launcher.subprocess, "run", run)
    assert launcher.main(["kiro", "--budget", "1", "--kiro", "/kiro"]) == 0


@pytest.mark.parametrize("outside", [False, True])
def test_main_runs_codex_outside_the_fence_only_when_asked(layout, monkeypatch, outside):
    python = launcher.TREE / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o700)
    sandbox = launcher.TREE / "sandbox-exec"
    sandbox.touch(mode=0o700)
    monkeypatch.setattr(launcher, "SANDBOX_EXEC", sandbox)
    monkeypatch.setattr(launcher, "_codex_entry", lambda: launcher.TREE / "entry.js")
    monkeypatch.setattr(launcher, "_executable", lambda path: path)

    def run(command, *, env, **options):
        if outside:
            assert command[0] == str(python) and str(sandbox) not in command
        else:
            assert command[:2] == [str(sandbox), "-p"] and command[3] == str(python)
        assert command[-4:] == ["--acp-live-case", "codex", "--acp-live-budget", "1"]
        assert env["MACP_ACP_LIVE_FENCED"] == ("0" if outside else "1")
        assert env.get("MACP_ACP_LIVE_OUTSIDE_FENCE") == ("1" if outside else None)
        assert (env["MACP_ACP_LIVE_NODE"], env["MACP_ACP_LIVE_CODEX"]) == ("/node", "/codex")
        return launcher.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(launcher.subprocess, "run", run)
    flags = ["--outside-fence"] if outside else []
    command = ["codex", "--budget", "1", "--node", "/node", "--codex", "/codex", *flags]
    assert launcher.main(command) == 0


DARWIN_PROBE = """
import runpy
import sys
from pathlib import Path

module, root, results, home = map(Path, sys.argv[1:5])
persist = sys.argv[5] == "True"
provider = sys.argv[6]
namespace = runpy.run_path(str(module))
require_fence = namespace["require_fence"]
require_fence.__globals__.update(TREE=root.parent, ARTIFACTS=results.parent, _home=lambda: home)
require_fence(root, results, persist, provider)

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
grants, kept = namespace["home_grants"](provider)
for grant in grants:
    (grant / "state").mkdir()
for path in kept:
    denied(lambda: path.write_text("changed"))
denied(lambda: (home / ".kiro" / "settings" / "x").touch())
if provider != "codex":
    denied(lambda: (home / ".codex" / "sessions").mkdir())
"""


@pytest.mark.skipif(launcher.sys.platform != "darwin", reason="requires Darwin Seatbelt")
@pytest.mark.parametrize(
    ("persist", "provider"),
    [(False, "claude"), (True, "claude"), (False, "kiro"), (False, "codex")],
)
def test_darwin_fence_enforces_actual_writes(layout, persist, provider):
    if not launcher._check_operation()("file-write-data", Path("/private/tmp")):
        pytest.skip("nested Seatbelt profiles are unavailable under the outer write fence")
    root, results = layout
    home = launcher._home()
    (home / ".kiro" / "settings").mkdir(parents=True)
    (home / ".codex").mkdir()
    grants, kept = launcher.home_grants(provider)
    for path in grants:
        path.mkdir(parents=True, exist_ok=True)
    for path in kept:
        path.write_text("original")
    bucket = launcher._bucket(root)

    command = [
        str(launcher.SANDBOX_EXEC),
        "-p",
        launcher._profile(root, results, bucket if persist else None, provider),
        launcher.sys.executable,
        "-B",
        "-c",
        DARWIN_PROBE,
        str(_MODULE.resolve()),
        str(root),
        str(results),
        str(home),
        str(persist),
        provider,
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
    assert all((grant / "state").is_dir() for grant in grants)
    assert all(path.read_text() == "original" for path in kept)
