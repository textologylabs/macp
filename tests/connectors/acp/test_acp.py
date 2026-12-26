"""Exercise the ACP adapter's six verbs across real managed process pipes."""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import shutil
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp_fake import (
    DESCENDANT_LOCK,
    NATIVE_ID,
    OTHER_NATIVE_ID,
    STARTUP_ENV,
    configure,
    wire,
)
from claude_settings import claude_settings

from macp_connector_acp import _acp_rpc
from macp_connector_acp import driver as acp
from macp_connector_acp.driver import AcpDriver
from macp_connector_acp.settings import parse_settings
from macpd.agentops.credentials import SOCKET_ENV, TOKEN_ENV
from macpd.sessions.adapter import AdapterError
from macpd.sessions.host import ManagedHost


class RecordingHost(ManagedHost):
    def __init__(self, root, binary):
        self.launches = []
        self.revoked = []
        self.issued = []
        self.now_offset = timedelta()
        super().__init__(
            root,
            lambda sid: {
                "name": "macp",
                "command": binary,
                "args": ["--not-run"],
                "env": {TOKEN_ENV: "synthetic-mcp-token", SOCKET_ENV: str(root / "unused.sock")},
            },
            self.revoked.append,
        )

    async def launch(self, session_id, executable, args, *, cwd, env):
        self.launches.append((session_id, executable, tuple(args), cwd, dict(env)))
        return await super().launch(session_id, executable, args, cwd=cwd, env=env)

    def agent_ops_server(self, session_id):
        self.issued.append(session_id)
        return super().agent_ops_server(session_id)

    def now(self):
        return super().now() + self.now_offset


class Events:
    def __init__(self, on_ended=None):
        self.events = []
        self.queue = asyncio.Queue()
        self.on_ended = on_ended

    async def __call__(self, event):
        if event["kind"] == "ended" and self.on_ended is not None:
            self.on_ended()
        self.events.append(event)
        self.queue.put_nowait(event)

    async def next(self, kind):
        async def matching():
            while True:
                event = await self.queue.get()
                if event["kind"] == kind:
                    return event
                assert event["kind"] != "ended", event

        return await asyncio.wait_for(matching(), 5)

    def kind(self, name):
        return [event for event in self.events if event["kind"] == name]

    def text(self):
        return [event["block"] for event in self.kind("text")]


def write_version(binary, version):
    binary.write_text(
        f'#!/bin/sh\n[ "$1" = "--version" ] || exit 77\nprintf "{version} (Claude Code)\\n"\n'
    )
    binary.chmod(0o700)


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = tmp_path / "fixture-claude"
    write_version(binary, "2.1.400")
    entry = tmp_path / "fixture-acp.py"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    account = {
        "HOME": str(home),
        "USER": "fixture-user",
        "LOGNAME": "fixture-login",
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "LC_ALL": "C",
        "LC_CTYPE": "C",
        "SHELL": "/bin/sh",
    }
    for name, value in account.items():
        monkeypatch.setenv(name, value)
    for name in (
        TOKEN_ENV,
        SOCKET_ENV,
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "NODE_OPTIONS",
        "OTHER_TOKEN",
    ):
        monkeypatch.setenv(name, "fixture-do-not-inherit")
    monkeypatch.setattr(
        acp.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(
            pw_dir=str(home),
            pw_name=account["USER"],
        ),
    )
    return FixtureData(tmp_path, workspace, entry, binary, account)


class FixtureData:
    def __init__(self, root, workspace, entry, binary, account):
        self.root = root
        self.workspace = workspace
        self.entry = entry
        self.binary = binary
        self.account = account

    def launch(self, **replacements):
        return parse_settings(
            claude_settings(
                **(
                    {
                        "node": Path(sys.executable),
                        "entry": self.entry,
                        "claude": self.binary,
                    }
                    | replacements
                )
            )
        )

    def spec(self, identifier="first"):
        return {
            "id": identifier,
            "name": "Synthetic ACP",
            "folder": self.workspace,
            "profile": "neutral",
            "permissions": "ask",
            "model": None,
            "brief": None,
            "conversation": None,
        }

    @asynccontextmanager
    async def run(self, **replacements):
        host = RecordingHost(self.root / "scratch", self.binary)
        try:
            yield AcpDriver(host, self.launch(**replacements)), host
        finally:
            await host.close()


def run(case):
    asyncio.run(asyncio.wait_for(case(), 15))


async def opened(driver, spec, *, completed=False):
    assert await driver.open(spec) == {"native_id": NATIVE_ID, "state": "ready"}
    return {
        "spec": spec,
        "kind": "managed",
        "native_id": NATIVE_ID,
        "state": "ready",
        "tool_version": "fixture",
        "has_completed_turn": completed,
    }


def delivery(host, prompt, identifier="delivery"):
    return {
        "id": identifier,
        "frame": {"allowed": ["answer", "start_guide"]},
        "prompt": prompt,
        "expires_at": host.now() + timedelta(minutes=4),
    }


def requests(workspace, method=None):
    messages = [row["input"] for row in wire(workspace) if "input" in row]
    return messages if method is None else [row for row in messages if row.get("method") == method]


def outcomes(workspace):
    return [
        row["result"]["outcome"]
        for row in requests(workspace)
        if "outcome" in row.get("result", {})
    ]


async def prompt(driver, host, session, text, identifier="delivery", *, on_ended=None):
    events = Events(on_ended)
    await driver.deliver(session, delivery(host, text, identifier), events)
    return events


def assert_sequences(events):
    assert [event["seq"] for event in events.events] == list(range(1, len(events.events) + 1))
    assert len(events.kind("ended")) == 1
    assert events.events[-1]["kind"] == "ended"


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def assert_dead(pid):
    assert not process_alive(pid)


def descendant_lock_held(workspace):
    with (workspace / DESCENDANT_LOCK).open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def test_check_open_deliver_close_with_exact_child_launch(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            result = await driver.check()
            assert result["state"] == "ready"
            assert "2.1.400" in result["tool_version"]
            assert result["reason"] is None
            (version_launch,) = [item for item in host.launches if item[1] == fixture.binary]
            assert version_launch[2] == ("--version",)
            assert set(version_launch[-1]) == {
                "HOME",
                "PATH",
                "USER",
                "LOGNAME",
                "TMPDIR",
                "CLAUDE_CODE_TMPDIR",
            }

            first = await opened(driver, fixture.spec())
            first_events = await prompt(driver, host, first, "ready")
            assert (await first_events.next("ended"))["outcome"] == "completed"
            assert first_events.text() == ["READY"]
            assert_sequences(first_events)
            prompt_message = requests(fixture.workspace, "session/prompt")[0]
            assert prompt_message["params"] == {
                "sessionId": NATIVE_ID,
                "prompt": [{"type": "text", "text": "ready"}],
            }

            await opened(driver, fixture.spec("second"))
            native_launches = [item for item in host.launches if item[0] in {"first", "second"}]
            assert len(native_launches) == 2
            child_temps = set()
            for sid, executable, args, cwd, env in native_launches:
                assert executable == Path(sys.executable)
                assert args == (str(fixture.entry),)
                assert cwd == fixture.workspace
                assert set(env) == {
                    "HOME",
                    "PATH",
                    "USER",
                    "LOGNAME",
                    "TMPDIR",
                    "CLAUDE_CODE_TMPDIR",
                    "CLAUDE_CODE_EXECUTABLE",
                    "CLAUDE_AGENT_ACP_PROTOCOL",
                    "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR",
                }
                assert env["HOME"] == fixture.account["HOME"]
                assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
                assert env["USER"] == env["LOGNAME"] == "fixture-user"
                assert env["CLAUDE_CODE_EXECUTABLE"] == str(fixture.binary)
                assert env["CLAUDE_AGENT_ACP_PROTOCOL"] == "v1"
                assert env["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] == "1"
                assert env["CLAUDE_CODE_TMPDIR"] == env["TMPDIR"]
                child_temp = Path(env["TMPDIR"])
                assert child_temp.is_relative_to(host.scratch(sid))
                assert child_temp.is_dir() and child_temp.stat().st_mode & 0o777 == 0o700
                child_temps.add(child_temp)
            assert len(child_temps) == 2

            launches = [row for row in wire(fixture.workspace) if "launch" in row]
            assert len(launches) == 2
            for invocation, item in zip(native_launches, launches, strict=True):
                assert item["launch"]["argv"] == [str(fixture.entry)]
                # The child interpreter may add STARTUP_ENV keys to its own environment.
                assert set(item["launch"]["environment_keys"]) - STARTUP_ENV == set(invocation[-1])
                assert item["launch"]["credential_present"] is False
                assert item["launch"]["unexpected_environment_count"] == 0
            assert (
                len(
                    {
                        row["pid"]
                        for row in wire(fixture.workspace)
                        if (row.get("input", {}).get("method") == "session/prompt")
                    }
                    | {launches[0]["pid"]}
                )
                == 1
            )

            await driver.close(first)
            assert_dead(launches[0]["pid"])
            assert "first" in host.revoked

    run(exercise)


@pytest.mark.parametrize(
    ("auth", "reason"),
    [
        ("required", "sign-in-needed"),
        ("api_key", "login-mismatch"),
    ],
)
def test_check_rejects_unusable_adapter_account(fixture, auth, reason):
    configure(fixture.root, auth=auth)

    async def exercise():
        async with fixture.run() as (driver, host):
            result = await driver.check()
            assert result["state"] == "blocked"
            assert result["reason"] == reason
            assert not any(requests(item[3], "session/prompt") for item in host.launches)

    run(exercise)


def test_check_reports_missing_installation_without_a_child(fixture):
    async def exercise():
        async with fixture.run(entry=fixture.root / "missing.py") as (driver, host):
            result = await driver.check()
            assert result["state"] == "blocked"
            assert result["reason"] == "not-installed"
            assert result["missing"] == ("adapter",)
            assert result["detail"] == "Missing or unusable Claude ACP launch components (adapter)."
            assert host.launches == []

    run(exercise)


def assert_neutral(message):
    params = message["params"]
    options = params["_meta"]["claudeCode"]["options"]
    assert options["settingSources"] == []
    assert options["settings"]["disableAllHooks"] is True
    assert options["strictMcpConfig"] is True
    assert options["persistSession"] is True
    # Without it the adapter drops bypassPermissions, which the bypass level maps to.
    assert options["allowDangerouslySkipPermissions"] is True
    assert {"configId": "mode", "value": "default"} in params["configOptions"]
    assert [server["name"] for server in params["mcpServers"]] == ["macp"]
    assert "synthetic-mcp-token" not in str(message)


def test_new_and_load_are_persistent_neutral_and_replay_is_fenced(fixture):
    configure(fixture.workspace, mode="plan", replay=True)

    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec(), completed=True)
            first_pid = wire(fixture.workspace)[0]["pid"]
            events = Events()
            assert await driver.recover(session, [], events) == {
                "native_id": NATIVE_ID,
                "state": "ready",
            }
            assert events.events == []
            assert_dead(first_pid)
            for method in ("session/new", "session/load"):
                (request,) = requests(fixture.workspace, method)
                assert_neutral(request)
            assert requests(fixture.workspace, "session/prompt") == []

            live = await prompt(driver, host, session, "stray")
            assert (await live.next("ended"))["outcome"] == "completed"
            assert live.text() == ["READY"]
            assert_sequences(live)

    run(exercise)


def test_manual_mode_must_be_verified(fixture):
    configure(fixture.workspace, mode="acceptEdits", ignore_mode_request=True)

    async def exercise():
        async with fixture.run() as (driver, _host):
            with pytest.raises(AdapterError):
                await driver.open(fixture.spec())
            assert requests(fixture.workspace, "session/prompt") == []

    run(exercise)


def test_lost_completed_native_session_is_not_silently_replaced(fixture):
    configure(fixture.workspace, missing=True)

    async def exercise():
        async with fixture.run() as (driver, _host):
            session = await opened(driver, fixture.spec(), completed=True)
            events = Events()
            with pytest.raises(AdapterError) as failure:
                await driver.recover(session, [], events)
            assert failure.value.code == "native-missing"
            assert len(requests(fixture.workspace, "session/new")) == 1
            assert requests(fixture.workspace, "session/prompt") == []

    run(exercise)


def test_recover_unused_session_can_rebind_and_cannot_replay_a_delivery(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            configure(fixture.workspace, missing=True, new_id=OTHER_NATIVE_ID)
            events = Events()
            previous = {"delivery": delivery(host, "held"), "last_sequence": 2}
            assert await driver.recover(session, [previous], events) == {
                "native_id": OTHER_NATIVE_ID,
                "state": "ready",
            }
            assert not any(
                event["kind"] in {"text", "activity", "permission"} for event in events.events
            )
            assert requests(fixture.workspace, "session/prompt") == []
            rebound = await prompt(driver, host, session | {"native_id": OTHER_NATIVE_ID}, "ready")
            assert (await rebound.next("ended"))["outcome"] == "completed"
            assert (
                requests(fixture.workspace, "session/prompt")[0]["params"]["sessionId"]
                == OTHER_NATIVE_ID
            )

    run(exercise)


def test_recover_rejects_non_manual_mode_before_prompt(fixture):
    async def exercise():
        async with fixture.run() as (driver, _host):
            session = await opened(driver, fixture.spec(), completed=True)
            configure(fixture.workspace, mode="acceptEdits", ignore_mode_request=True, replay=True)
            events = Events()
            with pytest.raises(AdapterError):
                await driver.recover(session, [], events)
            assert events.events == []
            assert requests(fixture.workspace, "session/prompt") == []

    run(exercise)


def test_usage_and_activity_share_serial_prompt_stream(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            events = await prompt(driver, host, session, "stream")
            assert (await events.next("ended"))["outcome"] == "completed"
            assert events.events[0]["kind"] == "accepted"
            assert events.text() == ["BE", "FORE", "AF", "TER"]
            assert [
                (item["id"], item["origin"], item["status"]) for item in events.kind("activity")
            ] == [
                ("outside", "external", "started"),
                ("outside", "external", "completed"),
                ("service", "service", "started"),
                ("service", "service", "completed"),
            ]
            usage = events.kind("usage")
            figures = {
                scope: [item["figures"] for item in usage if item["scope"] == scope]
                for scope in ("snapshot", "cumulative", "turn")
            }
            assert [item["context_tokens"] for item in figures["snapshot"]] == [36, 50]
            assert [item["cost_usd"] for item in figures["cumulative"]] == [0.125, 0.25]
            assert {item["source"] for item in usage} == {"claude-agent-acp"}
            assert figures["turn"] == [
                {
                    "input_tokens": 2,
                    "output_tokens": 7,
                    "cache_read_tokens": 10,
                    "cache_write_tokens": 31,
                    "context_tokens": None,
                    "cost_usd": None,
                }
            ]
            assert_sequences(events)

    run(exercise)


@pytest.mark.parametrize(
    ("decision", "expire", "expected", "status"),
    [
        (
            {"decision": "allow", "remember": True},
            False,
            {"outcome": "selected", "optionId": "one-yes"},
            "completed",
        ),
        ({"decision": "deny"}, False, {"outcome": "selected", "optionId": "one-no"}, "denied"),
        ({"decision": "allow"}, True, {"outcome": "selected", "optionId": "one-no"}, "denied"),
        (None, False, {"outcome": "cancelled"}, "failed"),
    ],
)
def test_permission_settlement_uses_one_shot_options(fixture, decision, expire, expected, status):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            events = await prompt(driver, host, session, "permit")
            permission = await events.next("permission")
            assert permission["action"] == "command"
            assert permission["tool_call_id"] == "tool-1"
            assert permission["detail"]["command"] == "mkdir fixture-only"
            assert outcomes(fixture.workspace) == []
            if expire:
                host.now_offset += timedelta(minutes=10)
            await permission["settle"](decision)
            await events.next("ended")
            await permission["settle"](decision)
            assert outcomes(fixture.workspace) == [expected]
            assert events.kind("activity")[-1]["status"] == status
            assert not (fixture.workspace / "fixture-only").exists()
            assert_sequences(events)

    run(exercise)


def test_two_permissions_can_settle_in_reverse_order(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            events = await prompt(driver, host, session, "two-permissions")
            first = await events.next("permission")
            second = await events.next("permission")
            assert first["id"] != second["id"]
            await second["settle"]({"decision": "deny"})
            rejected = await events.next("activity")
            assert (rejected["id"], rejected["status"]) == ("tool-2", "denied")
            await first["settle"]({"decision": "allow"})
            assert (await events.next("ended"))["outcome"] == "completed"
            assert outcomes(fixture.workspace) == [
                {"outcome": "selected", "optionId": "one-no"},
                {"outcome": "selected", "optionId": "one-yes"},
            ]
            assert [
                event["id"]
                for event in events.kind("activity")
                if (event["status"] in {"completed", "denied"})
            ] == ["tool-2", "tool-1"]
            assert_sequences(events)

    run(exercise)


@pytest.mark.parametrize("label", ["withdraw-pending", "withdraw-decided"])
def test_native_withdrawal_only_withdraws_live_permission(fixture, label):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            events = await prompt(driver, host, session, label)
            first = await events.next("permission")
            second = await events.next("permission")
            assert (first["tool_call_id"], second["tool_call_id"]) == ("tool-1", "tool-2")
            expected_replies = []
            if label == "withdraw-pending":
                withdrawn = await events.next("permission-withdrawn")
                assert withdrawn["tool_call_id"] == "tool-1"
                await first["settle"]({"decision": "allow"})
                assert outcomes(fixture.workspace) == []
            else:
                await first["settle"]({"decision": "allow"})
                completed = await events.next("activity")
                assert (completed["id"], completed["status"]) == ("tool-1", "completed")
                assert events.kind("permission-withdrawn") == []
                expected_replies.append({"outcome": "selected", "optionId": "one-yes"})
            await second["settle"]({"decision": "deny"})
            assert (await events.next("ended"))["outcome"] == "completed"
            expected_replies.append({"outcome": "selected", "optionId": "one-no"})
            assert outcomes(fixture.workspace) == expected_replies
            assert requests(fixture.workspace, "session/cancel") == []
            assert events.text() == ["AFTER"]
            assert_sequences(events)

    run(exercise)


def test_unavailable_deny_option_cancels_prompt(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            events = await prompt(driver, host, session, "no-deny")
            assert (await events.next("ended"))["outcome"] == "interrupted"
            assert events.kind("permission") == []
            assert len(requests(fixture.workspace, "session/cancel")) == 1
            assert all(
                item.get("optionId") not in {"one-yes", "always"}
                for item in outcomes(fixture.workspace)
            )
            assert_sequences(events)

    run(exercise)


def test_only_exact_bundled_guide_is_automatically_allowed(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            exact = await prompt(driver, host, session, "guide", "exact")
            assert (await exact.next("ended"))["outcome"] == "completed"
            assert exact.kind("permission") == []
            assert {item["origin"] for item in exact.kind("activity")} == {"service"}

            lookalike = await prompt(driver, host, session, "lookalike", "lookalike")
            await (await lookalike.next("permission"))["settle"]({"decision": "deny"})
            await lookalike.next("ended")
            assert {item["origin"] for item in lookalike.kind("activity")} == {"external"}
            assert outcomes(fixture.workspace) == [
                {"outcome": "selected", "optionId": "one-yes"},
                {"outcome": "selected", "optionId": "one-no"},
            ]

    run(exercise)


def test_reply_after_failed_guide_calls_completes_and_reaps_before_the_next_turn(fixture):
    # The live shape: two permitted start_guide calls end failed, then a full reply and
    # usage arrive and the prompt ends with end_turn. The reply must not be discarded.
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec(), completed=True)
            first_pid = wire(fixture.workspace)[0]["pid"]
            alive_at_end = []
            events = await prompt(
                driver,
                host,
                session,
                "guide-failed",
                on_ended=lambda: alive_at_end.append(process_alive(first_pid)),
            )
            ended = await events.next("ended")
            assert (ended["outcome"], ended.get("reason")) == ("completed", None)
            assert ended["stop_reason"] == "end_turn"
            assert events.text() == ["AFTER", " REPLY"]
            assert [item.get("status") for item in events.kind("activity")][-2:] == [
                "failed",
                "failed",
            ]
            assert [item["scope"] for item in events.kind("usage")] == [
                "snapshot",
                "cumulative",
                "turn",
            ]
            assert events.kind("permission") == []
            # The unconfirmed calls still reap the child and revoke its credential first.
            assert alive_at_end == [False]
            assert host.revoked == ["first"]
            assert_sequences(events)

            following = await prompt(driver, host, session, "ready", "following")
            assert (await following.next("ended"))["outcome"] == "completed"
            assert following.text() == ["READY"]
            (loaded,) = requests(fixture.workspace, "session/load")
            assert loaded["params"]["sessionId"] == NATIVE_ID

    run(exercise)


@pytest.mark.parametrize("label", ["cancel-before", "cancel-after", "cancel-ignore"])
def test_interrupt_waits_for_terminal_or_host_reap(fixture, monkeypatch, label):
    monkeypatch.setattr(acp, "_CANCEL_TIMEOUT", 0.2)

    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            pid = wire(fixture.workspace)[0]["pid"]
            events = await prompt(driver, host, session, label)
            if label != "cancel-before":
                assert (await events.next("text"))["block"] == "partial"
            assert await driver.interrupt(session, "different-delivery") is False
            assert await driver.interrupt(session, "delivery") is True
            ended = await events.next("ended")
            assert ended["outcome"] == "interrupted"
            for item in events.kind("usage"):
                if item["scope"] == "turn":
                    assert all(value is None for value in item["figures"].values())
            if label == "cancel-before":
                assert events.kind("accepted") == []
                assert events.kind("usage") == []
            assert len(requests(fixture.workspace, "session/cancel")) == 1
            assert_sequences(events)
            if label == "cancel-ignore":
                assert_dead(pid)
            else:
                assert bool(events.text()) is (label == "cancel-after")
                next_events = await prompt(driver, host, session, "ready", "reused")
                assert (await next_events.next("ended"))["outcome"] == "completed"
                assert next_events.text() == ["READY"]
                assert {row["pid"] for row in wire(fixture.workspace)} == {pid}

    run(exercise)


@pytest.mark.parametrize("failure", ["error", "timeout", "cancel"])
def test_partial_prompt_write_reaps_before_deliver_returns(fixture, monkeypatch, failure):
    async def exercise():
        async with fixture.run() as (driver, host):
            launch = host.launch
            partial = asyncio.Event()

            async def intercept_launch(session_id, executable, args, **kwargs):
                process = await launch(session_id, executable, args, **kwargs)
                if tuple(args) != (str(fixture.entry),):
                    return process
                write = process.write

                async def intercept_write(data):
                    if b'"method":"session/prompt"' not in data:
                        await write(data)
                        return
                    await write(data[:-1])  # Leave an incomplete ACP frame in the pipe.
                    partial.set()
                    if failure == "error":
                        raise BrokenPipeError("synthetic raw write error")
                    await asyncio.Future()

                monkeypatch.setattr(process, "write", intercept_write)
                return process

            monkeypatch.setattr(host, "launch", intercept_launch)
            session = await opened(driver, fixture.spec())
            pid = wire(fixture.workspace)[0]["pid"]
            events = Events()
            if failure == "timeout":
                monkeypatch.setattr(_acp_rpc, "_WRITE_TIMEOUT", 0.1)
            handoff = asyncio.create_task(driver.deliver(session, delivery(host, "ready"), events))
            await asyncio.wait_for(partial.wait(), 2)
            if failure == "cancel":
                handoff.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await handoff
            else:
                with pytest.raises(AdapterError) as error:
                    await handoff
                assert error.value.code == "stream-invalid"
                assert "synthetic" not in error.value.detail
            assert events.events == []
            assert host.revoked == ["first"]
            assert_dead(pid)

    run(exercise)


def test_next_delivery_automatically_loads_after_reaping_ignored_cancel(fixture, monkeypatch):
    monkeypatch.setattr(acp, "_CANCEL_TIMEOUT", 0.7)

    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec(), completed=True)
            first_pid = wire(fixture.workspace)[0]["pid"]
            events = await prompt(driver, host, session, "cancel-ignore")
            await events.next("text")
            with pytest.raises(AdapterError) as busy:
                await prompt(driver, host, session, "ready", "before-cancel")
            assert busy.value.code == "busy"

            stopping = asyncio.create_task(driver.interrupt(session, "delivery"))

            async def observe_cancel():
                while not requests(fixture.workspace, "session/cancel"):
                    await asyncio.sleep(0.005)

            try:
                await asyncio.wait_for(observe_cancel(), 0.5)
                with pytest.raises(AdapterError) as still_busy:
                    await prompt(driver, host, session, "ready", "during-cancel")
                assert still_busy.value.code == "busy"
            finally:
                assert await stopping
            assert (await events.next("ended"))["outcome"] == "interrupted"
            assert_dead(first_pid)
            assert len(requests(fixture.workspace, "session/prompt")) == 1

            assert host.revoked == ["first"]
            queued = await prompt(driver, host, session, "ready", "after-recovery")
            assert (await queued.next("ended"))["outcome"] == "completed"
            assert queued.text() == ["READY"]
            launches = [row["pid"] for row in wire(fixture.workspace) if "launch" in row]
            assert len(launches) == 2 and launches[0] != launches[1]
            (loaded,) = requests(fixture.workspace, "session/load")
            assert loaded["params"]["sessionId"] == NATIVE_ID
            assert host.issued == ["first", "first"]
            assert [
                item["params"]["prompt"][0]["text"]
                for item in requests(fixture.workspace, "session/prompt")
            ] == ["cancel-ignore", "ready"]

    run(exercise)


@pytest.mark.parametrize(
    ("label", "outcome", "reason"),
    [
        ("no-deny-ignore", "interrupted", "interrupted"),
        ("auth-loss-ignore", "failed", "sign-in-needed"),
    ],
)
def test_driver_cancel_reaps_group_and_revokes_before_terminal(
    fixture, monkeypatch, label, outcome, reason
):
    monkeypatch.setattr(acp, "_CANCEL_TIMEOUT", 0.6)

    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            leader_pid = wire(fixture.workspace)[0]["pid"]
            terminal_state = []
            events = await prompt(
                driver,
                host,
                session,
                label,
                on_ended=lambda: terminal_state.append(
                    (
                        process_alive(leader_pid),
                        descendant_lock_held(fixture.workspace),
                        tuple(host.revoked),
                    )
                ),
            )

            async def observe_cancel():
                while not requests(fixture.workspace, "session/cancel"):
                    await asyncio.sleep(0.005)

            await asyncio.wait_for(observe_cancel(), 2)
            assert descendant_lock_held(fixture.workspace)
            assert host.revoked == []
            ended = await events.next("ended")
            assert (ended["outcome"], ended["reason"]) == (outcome, reason)
            assert terminal_state == [(False, False, ("first",))]
            assert len(requests(fixture.workspace, "session/cancel")) == 1
            assert events.kind("permission") == []
            assert events.text() == []
            assert_sequences(events)

    run(exercise)


def test_recovery_rechecks_downgraded_cli_before_descriptor(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            assert (await driver.check())["state"] == "ready"
            session = await opened(driver, fixture.spec(), completed=True)
            leader_pid = wire(fixture.workspace)[0]["pid"]
            assert host.issued == ["first"]
            replacement = fixture.binary.with_name("old-claude")
            write_version(replacement, "2.1.323")
            replacement.replace(fixture.binary)

            with pytest.raises(AdapterError) as downgraded:
                await driver.recover(session, [], Events())
            assert downgraded.value.code == "update-needed"
            assert host.issued == ["first"]
            assert host.revoked == ["first"]
            assert_dead(leader_pid)
            assert len(requests(fixture.workspace, "session/new")) == 1
            assert requests(fixture.workspace, "session/load") == []
            assert requests(fixture.workspace, "session/prompt") == []
            assert [item[2] for item in host.launches if item[1] == fixture.binary] == [
                ("--version",),
                ("--version",),
            ]

    run(exercise)


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ('printf "unknown\\n"', "version-check-failed"),
        ('printf "2.1.400 (Claude Code)\\n"; exit 3', "version-check-failed"),
        ("printf '%0300d\\n' 0", "version-check-failed"),
        ('printf "2.1.400\\377 (Claude Code)\\n"', "version-check-failed"),
        ('printf "2.1.323 (Claude Code)\\n"', "update-needed"),
    ],
)
def test_version_check_names_an_unreadable_answer_apart_from_an_old_version(
    fixture, script, reason
):
    fixture.binary.write_text(f"#!/bin/sh\n{script}\n")

    async def exercise():
        async with fixture.run() as (driver, host):
            result = await driver.check()
            assert (result["state"], result["reason"]) == ("blocked", reason)
            assert result["detail"] == driver._details[reason]

    run(exercise)


@pytest.mark.parametrize(
    ("tested", "state", "reason"),
    [
        ({"minimum": "0.109.0", "maximum": "0.109.0"}, "ready", None),
        ({"minimum": "0.100.0", "maximum": "0.108.0"}, "blocked", "untested-version"),
        ({"minimum": "0.110.0", "maximum": "0.120.0"}, "blocked", "update-needed"),
        ("0.109.0-fixture", "blocked", "update-needed"),
    ],
)
def test_adapter_version_is_checked_against_its_tested_range(fixture, tested, state, reason):
    # The fake adapter reports 0.109.0.
    raw = claude_settings(Path(sys.executable), fixture.entry, fixture.binary)
    settings = parse_settings({**raw, "agentVersion": tested})

    async def exercise():
        host = RecordingHost(fixture.root / "scratch", fixture.binary)
        try:
            driver = AcpDriver(host, settings)
            result = await driver.check()
            assert (result["state"], result["reason"]) == (state, reason)
            if reason is not None:
                assert result["detail"] == driver._details[reason]
        finally:
            await host.close()

    run(exercise)


@pytest.mark.parametrize("reported", [None, "0.109", "0.109.0-beta.1", 109])
def test_an_unreadable_adapter_version_is_untested(fixture, reported):
    async def exercise():
        async with fixture.run() as (driver, host):
            with pytest.raises(AdapterError) as error:
                driver._agent_version(reported)
            assert error.value.code == "untested-version"

    run(exercise)


def test_version_check_reports_a_removed_probe_program_as_not_installed(fixture, monkeypatch):
    async def exercise():
        async with fixture.run() as (driver, host):
            # Removed between the component check and the version probe.
            monkeypatch.setattr(driver, "_missing", lambda: ())
            fixture.binary.unlink()
            result = await driver.check()
            assert (result["state"], result["reason"]) == ("blocked", "not-installed")
            assert host.launches == []

    run(exercise)


@pytest.mark.parametrize(
    ("program", "reason"),
    [("gone", "not-installed"), ("unrunnable", "launch-failed")],
)
def test_launch_failure_names_a_removed_program(fixture, monkeypatch, program, reason):
    node = fixture.root / "fixture-node"
    if program == "unrunnable":
        node.write_bytes(b"\x00\x01\x02\x03")
        node.chmod(0o700)

    async def no_version():
        return None

    async def exercise():
        async with fixture.run(node=node) as (driver, host):
            monkeypatch.setattr(driver, "_missing", lambda: ())
            monkeypatch.setattr(driver, "_version", no_version)
            result = await driver.check()
            assert (result["state"], result["reason"]) == ("blocked", reason)

    run(exercise)


def test_check_reports_an_agent_that_exits_before_initialize(fixture):
    configure(fixture.root, exit_on_initialize=True)

    async def exercise():
        async with fixture.run() as (driver, host):
            result = await driver.check()
            assert (result["state"], result["reason"]) == ("blocked", "agent-exited")
            assert result["detail"] == driver._details["agent-exited"]

    run(exercise)


@pytest.mark.parametrize(
    ("label", "reason"),
    [
        ("malformed", "stream-invalid"),
        ("lone-surrogate", "stream-invalid"),
        ("oversized", "stream-invalid"),
        ("exit", "agent-exited"),
        ("prompt-auth", "sign-in-needed"),
        ("prompt-refused", "agent-refused"),
        ("prompt-auth-notify", "sign-in-needed"),
        ("changed-mode", "stream-invalid"),
    ],
)
def test_failed_stream_has_one_terminal_and_no_fabricated_reply(fixture, label, reason):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            pid = wire(fixture.workspace)[0]["pid"]
            terminal_state = []
            events = await prompt(
                driver,
                host,
                session,
                label,
                on_ended=lambda: terminal_state.append((process_alive(pid), tuple(host.revoked))),
            )
            ended = await events.next("ended")
            assert ended["outcome"] == "failed"
            if label in {"malformed", "lone-surrogate", "oversized", "exit"}:
                assert terminal_state == [(False, ("first",))]
            assert ended["reason"] == reason
            assert events.text() == []
            assert events.kind("usage") == []
            assert_sequences(events)

    run(exercise)


def test_unknown_update_kind_is_logged_and_the_reply_still_arrives(fixture, caplog):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            with caplog.at_level(logging.INFO):
                events = await prompt(driver, host, session, "unknown-update")
                assert (await events.next("ended"))["outcome"] == "completed"
            assert events.text() == ["READY"]
            assert_sequences(events)
            assert "sent an unknown update kind" in caplog.text
            assert "future_annotation" not in caplog.text

    run(exercise)
