"""Validate connector settings and run the connector with agent-neutral settings."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from acp_fake import NATIVE_ID
from claude_settings import claude_settings

from macp_connector_acp.driver import AcpDriver
from macp_connector_acp.settings import AcpSettings, AgentVersion, SettingsError, parse_settings
from macpd.agentops.credentials import SOCKET_ENV, TOKEN_ENV
from macpd.sessions.host import ManagedHost

_ROOT = Path(__file__).resolve().parents[3]
_PACKAGE = _ROOT / "connectors" / "acp" / "macp_connector_acp"
_SECRET = "fixture-value-never-echoed"
_AUTH = {
    "method": "auth/status",
    "metaKey": "fixture",
    "acceptedKind": "account",
    "acceptedPlans": "team",
    "login": "Fixture account",
}


_COMMAND_RULE = {"action": "command", "command": "command", "cwd": "cwd"}


def test_parse_accepts_claude_and_empty_settings():
    node, entry, claude = Path("/fixture/node"), Path("/fixture/entry"), Path("/fixture/claude")
    settings = parse_settings(claude_settings(node, entry, claude))
    assert settings.command == (str(node), str(entry))
    assert [item.name for item in settings.requires] == ["node", "adapter", "claude"]
    assert settings.tool_version is not None and settings.tool_version.minimum == (2, 1, 324)
    assert settings.auth is not None and settings.auth.accepted_plans.fullmatch("Claude Max")
    assert set(settings.actions) == {"Bash", "Write", "Edit"}
    bash = settings.actions["Bash"]
    assert bash.extras == ("description", "command_description", "timeout")
    assert bash.cwd_fallback == "session"
    plain = parse_settings({"actions": {"Tool": _COMMAND_RULE}}).actions["Tool"]
    assert (plain.extras, plain.cwd_fallback) == ((), None)
    assert (settings.label, settings.tool) == ("Claude ACP", "Claude Code")
    assert parse_settings({}) == parse_settings(None) == AcpSettings()
    assert parse_settings({"futureMember": _SECRET}) == AcpSettings()
    levels = {"ask": {"mode": "default", "future": True}, "allow-edits": {"mode": "acceptEdits"}}
    assert parse_settings({"permissionLevels": levels}).level_modes == {
        "ask": "default",
        "allow-edits": "acceptEdits",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.109.0", AgentVersion((0, 109, 0), (0, 109, 0))),
        ("0.109.0-fixture", "0.109.0-fixture"),
        ({"minimum": "0.109.0", "maximum": "0.120.3"}, AgentVersion((0, 109, 0), (0, 120, 3))),
        ({"minimum": "1.0.0", "maximum": "1.0.0"}, AgentVersion((1, 0, 0), (1, 0, 0))),
    ],
)
def test_agent_version_is_an_exact_version_or_a_tested_range(value, expected):
    assert parse_settings({"agentVersion": value}).agent_version == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        7,
        [],
        {"minimum": "0.109.0"},
        {"minimum": "0.109.0", "maximum": "0.109.0", "tested": True},
        {"minimum": "0.110.0", "maximum": "0.109.0"},
        {"minimum": "0.109.0", "maximum": "0.110.0-beta"},
        {"minimum": 109, "maximum": "0.110.0"},
    ],
)
def test_a_malformed_agent_version_is_rejected(value):
    with pytest.raises(SettingsError) as error:
        parse_settings({"agentVersion": value})
    assert error.value.field == "agentVersion"


@pytest.mark.parametrize("folder", ["claude-code", "codex", "kiro"])
def test_builtin_provider_settings_parse_with_a_launch_command(folder):
    manifest = json.loads((_ROOT / "providers" / folder / "provider.json").read_bytes())
    assert manifest["connector"]["id"] == "acp"
    settings = parse_settings(manifest["connector"]["settings"])
    assert settings.command and all(settings.command)


def test_codex_settings_run_the_recorded_cli_through_the_adapter():
    manifest = json.loads((_ROOT / "providers" / "codex" / "provider.json").read_bytes())
    settings = parse_settings(manifest["connector"]["settings"])
    assert settings.command == ("node", "{program:codex-acp}")
    assert settings.environment == {"CODEX_PATH": "{program:codex}"}
    assert settings.tool_version is not None
    match = settings.tool_version.pattern.fullmatch("codex-cli 0.172.0\n")
    assert match is not None and match[1] == "0.172.0"
    assert settings.tool_version.minimum == (0, 166, 0)
    assert settings.agent_version == AgentVersion((2, 18, 0), (2, 18, 0))
    assert set(settings.references()) == {"node", "codex-acp", "codex"}
    assert settings.level_modes == {
        "read-only": "read-only",
        "workspace": "workspace-write",
        "auto": "agent",
        "full-access": "agent-full-access",
    }
    assert settings.auth is None and settings.initial_mode is None and not settings.actions


@pytest.mark.parametrize(
    ("settings", "name"),
    [
        ({"command": _SECRET}, "command"),
        ({"command": [sys.executable, ""]}, "command"),
        ({"environment": {"1-INVALID": _SECRET}}, "environment"),
        ({"environment": {"PATH": _SECRET}}, "environment"),
        ({"environment": {"TMPDIR": _SECRET}}, "environment"),
        ({"environment": {TOKEN_ENV: _SECRET}}, "environment"),
        ({"requires": [{"name": "tool", "path": _SECRET, "access": "read"}]}, "requires"),
        (
            {"toolVersion": {"command": ["/bin/tool"], "pattern": f"{_SECRET}[0-9]+"}},
            "toolVersion.pattern",
        ),
        (
            {"toolVersion": {"command": ["/bin/tool"], "pattern": "([0-9]+)-([0-9]+)"}},
            "toolVersion.pattern",
        ),
        (
            {"toolVersion": {"command": ["/bin/tool"], "pattern": "(.+)", "minimum": "2.1"}},
            "toolVersion.minimum",
        ),
        ({"clientCapabilities": {"fs": {"readTextFile": True}}}, "clientCapabilities"),
        ({"actions": {"Tool": {"action": _SECRET}}}, "actions"),
        ({"actions": {"Tool": {**_COMMAND_RULE, "extras": _SECRET}}}, "actions"),
        ({"actions": {"Tool": {**_COMMAND_RULE, "extras": [_SECRET, 1]}}}, "actions"),
        ({"actions": {"Tool": {**_COMMAND_RULE, "extras": ["command"]}}}, "actions"),
        ({"actions": {"Tool": {**_COMMAND_RULE, "extras": ["cwd"]}}}, "actions"),
        ({"actions": {"Tool": {**_COMMAND_RULE, "cwdFallback": _SECRET}}}, "actions"),
        ({"actions": {"Tool": {**_COMMAND_RULE, "cwdFallback": True}}}, "actions"),
        ({"auth": {**_AUTH, "login": "x" * 257}}, "auth.login"),
        ({"auth": {**_AUTH, "signInDetail": "x" * 513}}, "auth.signInDetail"),
        ({"auth": {**_AUTH, "mismatchDetail": "x" * 513}}, "auth.mismatchDetail"),
        (
            {"requires": [{"name": "tool", "path": "/bin/tool", "access": "read"}] * 32},
            "requires",
        ),
        ({"selectableModes": _SECRET}, "selectableModes"),
        ({"selectableModes": ["x" * 129]}, "selectableModes"),
        ({"permissionLevels": _SECRET}, "permissionLevels"),
        ({"permissionLevels": {"Fixture-Value": {"mode": "default"}}}, "permissionLevels"),
        ({"permissionLevels": {"a" * 65: {"mode": "default"}}}, "permissionLevels"),
        ({"permissionLevels": {"ask": _SECRET}}, "permissionLevels"),
        ({"permissionLevels": {"ask": {}}}, "permissionLevels"),
        ({"permissionLevels": {"ask": {"mode": "x" * 129}}}, "permissionLevels"),
        (
            {"permissionLevels": {f"level-{n}": {"mode": "default"} for n in range(17)}},
            "permissionLevels",
        ),
        ({"environment": {"TOOL": "{program:Fixture-Value-Never-Echoed}"}}, "environment"),
        ({"environment": {"TOOL": "{program:" + _SECRET}}, "environment"),
        ({"environment": {"TOOL": "{program:}"}}, "environment"),
        # A bare name or placeholder name follows the 64-character program-name rule.
        ({"environment": {"TOOL": "{program:" + "a" * 65 + "}"}}, "environment"),
        ({"command": ["a" * 65]}, "command"),
        ({"command": ["Example-Agent"]}, "command"),
        ({"command": ["example-node", "{program:" + _SECRET + "/x}"]}, "command"),
        ({"command": ["example-node", "{program:example-agent"]}, "command"),
        (
            {"toolVersion": {"command": ["example-node", "{program:}"], "pattern": "(.+)"}},
            "toolVersion.command",
        ),
        (
            {"toolVersion": {"command": ["a" * 300], "pattern": "(.+)"}},
            "toolVersion.command",
        ),
        (
            {
                "toolVersion": {
                    "command": ["example-tool"],
                    "pattern": "([0-9.]+)",
                    "environment": {"TOOL": "{program:" + _SECRET + "/x}"},
                }
            },
            "toolVersion.environment",
        ),
        (
            {"toolVersion": {"command": ["bin/" + _SECRET], "pattern": "(.+)"}},
            "toolVersion.command",
        ),
        (
            {
                "command": ["example-agent"],
                "environment": {"TOOL": "{program:example-tool}"},
                "requires": [{"name": "tool", "path": "/bin/tool", "access": "read"}] * 31,
            },
            "requires",
        ),
        (
            {
                "command": ["example-agent"],
                "environment": {
                    f"TOOL_{index}": f"{{program:tool-{index}}}" for index in range(32)
                },
            },
            "environment",
        ),
    ],
)
def test_parse_rejects_malformed_field_without_echoing_it(settings, name):
    with pytest.raises(SettingsError) as error:
        parse_settings(settings)
    assert error.value.field == name
    assert name in str(error.value)
    assert _SECRET not in str(error.value)


@pytest.mark.parametrize(
    "programs",
    [
        _SECRET,
        {"example-agent": f"relative/{_SECRET}"},
        {"example-agent": f"/{_SECRET}\0"},
        {"example-agent": "/" + "x" * 4096},
        {"example-agent": 7},
        {f"bin/{_SECRET}": "/fixture/agent"},
        {_SECRET.upper(): "/fixture/agent"},
        {"x" * 65: "/fixture/agent"},
        {f"tool-{index}": "/fixture/tool" for index in range(17)},
    ],
)
def test_parse_rejects_malformed_programs_without_echoing_them(programs):
    with pytest.raises(SettingsError) as error:
        parse_settings({"command": ["example-agent"]}, programs)
    assert error.value.field == "programs"
    assert _SECRET not in str(error.value)


def test_parse_reads_recorded_programs_and_bare_references():
    programs = {"example-agent": "/fixture/agent", "example-tool": "/fixture/tool"}
    settings = parse_settings(
        {
            "command": ["example-agent", "acp"],
            "environment": {"TOOL": "{program:example-tool}", "SCRATCH": "{scratch}"},
            "toolVersion": {
                "command": ["example-tool", "--version"],
                "pattern": "([0-9.]+)",
                "environment": {"AGENT": "{program:example-agent}"},
            },
        },
        programs,
    )
    assert settings.programs == {name: Path(path) for name, path in programs.items()}
    assert settings.references() == ("example-agent", "example-tool")
    assert parse_settings(None, programs).programs == settings.programs
    assert parse_settings({"command": ["/fixture/agent"]}).references() == ()


def _script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o700)
    return path


def test_a_bare_command_on_path_but_not_recorded_is_not_installed(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    _script(folder / "example-agent", "exit 0")
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")
    settings = parse_settings(
        {
            "command": ["example-agent"],
            "toolVersion": {"command": ["example-tool"], "pattern": "(.+)"},
        }
    )
    check = asyncio.run(AcpDriver(None, settings).check())
    assert check["missing"] == ("example-agent", "example-tool")
    assert (check["state"], check["reason"]) == ("blocked", "not-installed")
    assert str(folder) not in check["detail"]


def test_recorded_programs_launch_the_agent_and_its_version_check(tmp_path):
    entry = tmp_path / "generic-agent.py"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    agent = _script(tmp_path / "example-agent", f'exec "{sys.executable}" "{entry}" "$@"')
    tool = _script(tmp_path / "example-tool", "echo 1.2.3")
    settings = parse_settings(
        {
            "command": ["example-agent"],
            "environment": {"EXAMPLE_TOOL": "{program:example-tool}"},
            "toolVersion": {
                "command": ["example-tool", "--version"],
                "pattern": "([0-9.]+)\\s*",
                "minimum": "1.2.0",
                "environment": {"EXAMPLE_AGENT": "{program:example-agent}"},
            },
        },
        {"example-agent": str(agent), "example-tool": str(tool)},
    )

    async def exercise():
        host = LaunchRecorder(tmp_path / "scratch")
        try:
            check = await AcpDriver(host, settings).check()
        finally:
            await host.close()
        return check, host.launches

    check, launches = asyncio.run(asyncio.wait_for(exercise(), 15))
    assert (check["state"], check["tool_version"], check["missing"]) == ("ready", "1.2.3", ())
    version, started = launches
    assert (version[1], version[2]) == (tool, ("--version",))
    assert version[3]["EXAMPLE_AGENT"] == str(agent)
    assert (started[1], started[2]) == (agent, ())
    assert started[3]["EXAMPLE_TOOL"] == str(tool)
    tool.unlink()
    check = asyncio.run(AcpDriver(None, settings).check())
    assert (check["reason"], check["missing"]) == ("not-installed", ("example-tool",))


def test_an_interpreter_starts_the_recorded_script_it_is_given(tmp_path):
    entry = tmp_path / "example-agent.js"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    entry.chmod(0o700)
    interpreter = _script(tmp_path / "example-node", f'exec "{sys.executable}" "$@"')
    programs = {"example-node": str(interpreter), "example-agent": str(entry)}
    settings = parse_settings({"command": ["example-node", "{program:example-agent}"]}, programs)
    probe = parse_settings(
        {
            "command": ["/absent/agent"],
            "toolVersion": {
                "command": ["example-node", "{program:example-tool}", "--version"],
                "pattern": "(.+)",
            },
        }
    )
    assert settings.references() == ("example-node", "example-agent")
    assert probe.references() == ("example-node", "example-tool")

    async def exercise():
        host = LaunchRecorder(tmp_path / "scratch")
        try:
            check = await AcpDriver(host, settings).check()
        finally:
            await host.close()
        return check, host.launches

    check, launches = asyncio.run(asyncio.wait_for(exercise(), 15))
    assert check["state"] == "ready"
    # The interpreter starts by its recorded path, with the script's recorded path; no PATH.
    assert [(launch[1], launch[2]) for launch in launches] == [(interpreter, (str(entry),))]
    entry.unlink()
    check = asyncio.run(AcpDriver(None, settings).check())
    assert (check["reason"], check["missing"]) == ("not-installed", ("example-agent",))


def test_bounds_keep_check_results_and_native_ids_within_the_process_schemas():
    requires = [
        {"name": f"{index:02d}" + "x" * 62, "path": f"/absent/{index}", "access": "read"}
        for index in range(31)
    ]
    settings = {
        "command": ["/absent/agent"],
        "requires": requires,
        "label": "L" * 128,
        "nativeIdPattern": ".+",
    }
    # Missing components are found before anything is launched, so no host is needed.
    driver = AcpDriver(None, parse_settings(settings))
    check = asyncio.run(driver.check())
    assert check["missing"][0] == "command" and len(check["missing"]) == 32
    assert check["detail"] is not None and 1 <= len(check["detail"]) <= 512
    assert driver._native_id("x" * 512)
    assert not driver._native_id("x" * 513)


class LaunchRecorder(ManagedHost):
    def __init__(self, root):
        self.launches = []
        super().__init__(
            root,
            lambda sid: {
                "name": "macp",
                "command": Path(sys.executable),
                "args": ["--not-run"],
                "env": {TOKEN_ENV: "synthetic-mcp-token", SOCKET_ENV: str(root / "unused.sock")},
            },
            lambda sid: None,
        )

    async def launch(self, session_id, executable, args, *, cwd, env):
        self.launches.append((session_id, executable, tuple(args), dict(env)))
        return await super().launch(session_id, executable, args, cwd=cwd, env=env)


def test_command_only_settings_run_a_session(tmp_path):
    entry = tmp_path / "generic-agent.py"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec = {
        "id": "generic",
        "name": "Generic ACP",
        "folder": workspace,
        "profile": "neutral",
        "permissions": "ask",
        "model": None,
        "brief": None,
        "conversation": None,
    }

    async def exercise():
        host = LaunchRecorder(tmp_path / "scratch")
        try:
            driver = AcpDriver(host, parse_settings({"command": [sys.executable, str(entry)]}))
            check = await driver.check()
            assert check["state"] == "ready", check
            assert (check["tool_version"], check["login"]) == (None, None)
            assert await driver.open(spec) == {"native_id": NATIVE_ID, "state": "ready"}
            session = {
                "spec": spec,
                "kind": "managed",
                "native_id": NATIVE_ID,
                "state": "ready",
                "tool_version": None,
                "has_completed_turn": False,
            }
            events = []
            delivery = {
                "id": "delivery",
                "frame": {"allowed": ["answer"]},
                "prompt": "ready",
                "expires_at": host.now() + timedelta(minutes=4),
            }

            async def sink(event):
                events.append(event)

            await driver.deliver(session, delivery, sink)
            for _ in range(500):
                if any(event["kind"] == "ended" for event in events):
                    break
                await asyncio.sleep(0.01)
            assert [event["block"] for event in events if event["kind"] == "text"] == ["READY"]
            assert events[-1]["kind"] == "ended" and events[-1]["outcome"] == "completed"
            await driver.close(session)
            agent = [item for item in host.launches if item[0] == "generic"]
            assert [item[1:3] for item in agent] == [(Path(sys.executable), (str(entry),))]
            assert set(agent[0][3]) == {"HOME", "PATH", "USER", "LOGNAME", "TMPDIR"}
        finally:
            await host.close()

    asyncio.run(asyncio.wait_for(exercise(), 15))


def test_connector_code_names_no_agent_tool():
    sources = sorted(_PACKAGE.glob("*.py"))
    assert sources
    for source in sources:
        text = source.read_text(encoding="utf-8").casefold()
        for name in ("claude", "codex", "kiro"):
            assert name not in text, (source.name, name)
