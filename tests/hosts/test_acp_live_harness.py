"""Drive the live harness's own classes against the scripted ACP agent. No vendor runs.

The harness reaches the agent through the real process host, the connector program and
the tap, so this checks the live wiring and its evidence before an owner spends a prompt.
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

from macpd.api import Service

_LIVE = Path(__file__).parent / "acp_live"
_FAKE = Path(__file__).parents[1] / "connectors" / "acp" / "acp_fake.py"
_ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The harness imports the tap by its file name, as pytest does inside acp_live.
sys.modules.setdefault("acp_tap", _load("acp_tap", _LIVE / "acp_tap.py"))
harness = _load("acp_live_harness", _LIVE / "test_live.py")


@pytest.fixture
def root():
    # The service socket path must stay within the Unix limit.
    with tempfile.TemporaryDirectory(prefix=".lh-", dir=_ROOT) as temporary:
        root = Path(temporary)
        (root / "project").mkdir()
        (root / "tap").mkdir(mode=0o700)
        yield root


def _script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o700)
    return path


def _harness(root, monkeypatch, provider, tools):
    results = root / "results.jsonl"
    results.touch()
    launch = harness.Launch(provider, tools, root / "tap", 1, persist_session=False)
    capture = harness.Capture(monkeypatch, root / "tap", root / "project", 1)
    return harness.Harness(root, results, launch, capture)


def _evidence(live):
    return {
        entry.pop("step"): entry for entry in map(json.loads, live.results.read_text().splitlines())
    }


def _connector_proven(evidence):
    return all(evidence["connector"].values())


def _packaged_settings(live):
    package = live.config.providers[0]
    return json.loads((package / "provider.json").read_text())["connector"]["settings"]


def _repository_settings(folder):
    manifest = _ROOT / "providers" / folder / "provider.json"
    return json.loads(manifest.read_text())["connector"]["settings"]


def test_kiro_case_runs_through_the_connector_program_and_switches_modes(root, monkeypatch):
    agent = _script(root / "kiro-cli", f'exec "{sys.executable}" "{_FAKE}" "$@"')
    live = _harness(root, monkeypatch, "kiro", {"kiro": agent})
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.ready_turn("kiro")
        live.modes()
        program = live.capture.connectors[-1][3]
    evidence = _evidence(live)
    assert _connector_proven(evidence)
    assert evidence["kiro"] == {"answered": True, "ready": True}
    assert evidence["modes"] == {
        "available": True,
        "count": 3,
        "currentListed": True,
        "switched": True,
        "confirmed": True,
        "restored": True,
    }
    assert live.capture.prompts == live.expected_prompts == 1
    assert program != os.getpid()
    launched = json.loads((root / "project" / ".acp-fake-wire.jsonl").read_text().splitlines()[0])
    # The manifest's arguments stay after the installed program.
    assert launched["launch"]["argv"][1:] == ["acp"]
    assert _packaged_settings(live) == _repository_settings("kiro")
    assert set(live.programs) == {"kiro-cli"}


def _entry(root, name="adapter.js"):
    """A copy of the scripted agent as an installed adapter entry: private and executable."""
    entry = root / name
    shutil.copyfile(_FAKE, entry)
    entry.chmod(0o700)
    return entry


def test_claude_provider_package_opens_and_answers_through_the_connector(root, monkeypatch):
    entry = _entry(root)
    claude = _script(root / "claude", 'printf "2.1.400 (Claude Code)\\n"')
    tools = {"node": Path(sys.executable), "entry": entry, "claude": claude}
    live = _harness(root, monkeypatch, "claude", tools)
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.ready_turn("ready")
    evidence = _evidence(live)
    assert _connector_proven(evidence)
    assert evidence["ready"]["ready"] is True
    assert live.provider_id == "macp.claude-code"
    expected = _repository_settings("claude-code")
    expected["sessionMeta"]["claudeCode"]["options"]["persistSession"] = False
    assert _packaged_settings(live) == expected
    assert live.programs["claude"] == claude
    # The connector starts the recorded interpreter with the recorded adapter entry.
    assert set(live.programs) == {"claude", "claude-agent-acp", "node"}
    assert live.programs["claude-agent-acp"] == entry


def _codex(root):
    """A Codex CLI that reports a version the manifest accepts."""
    return _script(root / "codex", 'printf "codex-cli 0.172.0\\n"')


def _codex_agent(root):
    """Make the scripted agent, which reads its settings beside its entry, report the tested
    adapter version and Codex's modes."""
    modes = ["read-only", "workspace-write", "agent", "agent-full-access"]
    settings = {"agent_version": "2.18.0", "modes": modes}
    (root / ".acp-fake.json").write_text(json.dumps(settings))


def test_codex_probe_records_a_turn(root, monkeypatch):
    _codex_agent(root)
    codex = _codex(root)
    tools = {"node": Path(sys.executable), "entry": _entry(root, "codex-acp.js"), "codex": codex}
    live = _harness(root, monkeypatch, "codex", tools)
    with Service(live.workspace, sessions=live.config) as service:
        session = live.open(service, required=False)
        live.probe(session)
    probe = _evidence(live)["codex-probe"]
    assert probe["outcome"] == "turn-answered"
    assert (probe["spawned"], probe["initialize"], probe["sessionNew"]) == (
        True,
        "answered",
        "answered",
    )
    assert probe["promptError"] is None
    assert "agent_message_chunk" in probe["updateKinds"]
    assert probe["updateKinds"] == sorted(probe["updateKinds"])
    # The probe opens Codex at its most restrictive level.
    assert session["permissions"] == "read-only"
    assert live.expected_prompts == live.capture.prompts == 1
    assert _packaged_settings(live) == _repository_settings("codex")
    # The Codex CLI is recorded as supplied, outside the tap.
    assert set(live.programs) == {"codex-acp", "node", "codex"}
    assert live.programs["codex"] == codex


def test_codex_probe_records_an_adapter_that_stops_before_initialize(root, monkeypatch):
    entry = root / "codex-acp.js"
    entry.write_text("raise SystemExit(3)\n")
    entry.chmod(0o700)
    tools = {"node": Path(sys.executable), "entry": entry, "codex": _codex(root)}
    live = _harness(root, monkeypatch, "codex", tools)
    with Service(live.workspace, sessions=live.config) as service:
        live.probe(live.open(service, required=False))
    evidence = _evidence(live)
    assert evidence["codex-probe"]["outcome"] == "adapter-stopped-before-initialize"
    assert evidence["codex-probe"]["openReason"] is not None
    assert evidence["codex-probe"]["promptError"] is None
    assert evidence["codex-probe"]["updateKinds"] == []
    assert evidence["connector"]["hostLaunched"] is True
    assert live.expected_prompts == live.capture.prompts == 0
