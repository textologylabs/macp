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
from macp_connector_acp.settings import AcpSettings, SettingsError, parse_settings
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


def test_parse_accepts_claude_and_empty_settings():
    node, entry, claude = Path("/fixture/node"), Path("/fixture/entry"), Path("/fixture/claude")
    settings = parse_settings(claude_settings(node, entry, claude))
    assert settings.command == (str(node), str(entry))
    assert [item.name for item in settings.requires] == ["node", "adapter", "claude"]
    assert settings.tool_version is not None and settings.tool_version.minimum == (2, 1, 324)
    assert settings.auth is not None and settings.auth.accepted_plans.fullmatch("Claude Max")
    assert set(settings.actions) == {"Bash", "Write", "Edit"}
    assert (settings.label, settings.tool) == ("Claude ACP", "Claude Code")
    assert parse_settings({}) == parse_settings(None) == AcpSettings()
    assert parse_settings({"futureMember": _SECRET}) == AcpSettings()


@pytest.mark.parametrize("folder", ["claude-code", "codex", "kiro"])
def test_builtin_provider_settings_parse_with_a_launch_command(folder):
    manifest = json.loads((_ROOT / "providers" / folder / "provider.json").read_bytes())
    assert manifest["connector"]["id"] == "acp"
    settings = parse_settings(manifest["connector"]["settings"])
    assert settings.command and all(settings.command)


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
        ({"auth": {**_AUTH, "login": "x" * 257}}, "auth.login"),
        ({"auth": {**_AUTH, "signInDetail": "x" * 513}}, "auth.signInDetail"),
        ({"auth": {**_AUTH, "mismatchDetail": "x" * 513}}, "auth.mismatchDetail"),
        (
            {"requires": [{"name": "tool", "path": "/bin/tool", "access": "read"}] * 32},
            "requires",
        ),
        ({"selectableModes": _SECRET}, "selectableModes"),
        ({"selectableModes": ["x" * 129]}, "selectableModes"),
    ],
)
def test_parse_rejects_malformed_field_without_echoing_it(settings, name):
    with pytest.raises(SettingsError) as error:
        parse_settings(settings)
    assert error.value.field == name
    assert name in str(error.value)
    assert _SECRET not in str(error.value)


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
