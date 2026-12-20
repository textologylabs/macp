"""Process host parts in isolation: limits, programs, isolation and the channel."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

import pytest

from macpd.process import (
    Channel,
    ChannelFailure,
    Command,
    ConnectorProgram,
    ConnectorRef,
    MacOSIsolation,
    OversizeMessage,
    ProcessLimits,
    ProtocolViolation,
    ProviderSetup,
    RemoteError,
    RequestExpired,
    Unisolated,
    minimal_environment,
    platform_isolation,
    resolve_command,
)


def asynchronous(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


# Limits


def test_limits_defaults_and_validation():
    limits = ProcessLimits()
    assert limits.request_timeout == 30.0
    assert limits.max_message == 4 * 1024 * 1024
    for bad in (0, -1, float("inf"), float("nan"), True, "1"):
        with pytest.raises(ValueError):
            ProcessLimits(request_timeout=bad)
    with pytest.raises(ValueError):
        ProcessLimits(max_message=1.5)
    assert ProcessLimits(idle_timeout=0.1, max_message=1).idle_timeout == 0.1


def test_keepalive_limits_defaults_and_validation():
    limits = ProcessLimits()
    assert (limits.ping_interval, limits.ping_timeout, limits.ping_misses) == (30.0, 10.0, 2)
    with pytest.raises(ValueError):
        ProcessLimits(ping_misses=1.5)
    for name in ("ping_interval", "ping_timeout", "ping_misses"):
        with pytest.raises(ValueError):
            ProcessLimits(**{name: 0})
    assert ProcessLimits(ping_interval=0.05, ping_misses=1).ping_misses == 1


# Programs


def _manifest(**overrides):
    manifest = {
        "id": "example-agent",
        "providerApi": {"major": 1, "minMinor": 0},
        "connector": {"id": "fake", "settings": {"mode": "x"}},
        "capabilities": {"modes": {"major": 1, "minor": 2}},
    }
    manifest.update(overrides)
    return manifest


def _package(tmp_path):
    package = tmp_path / "package"
    (package / "bin").mkdir(parents=True)
    program = package / "bin" / "provider"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    return package


def test_from_manifest_defaults_to_provider_scope_without_command():
    setup = ProviderSetup.from_manifest(_manifest())
    assert setup.id == "example-agent"
    assert setup.min_minor == 0
    assert setup.process_scope == "provider"
    assert setup.command is None
    assert setup.connector == ConnectorRef("fake", {"mode": "x"})
    assert setup.capabilities == {"modes": (1, 2)}


def test_from_manifest_resolves_command_inside_package(tmp_path):
    package = _package(tmp_path)
    block = {"executable": "bin/provider", "args": ["--serve"]}
    setup = ProviderSetup.from_manifest(_manifest(command=block, processScope="session"), package)
    assert setup.process_scope == "session"
    assert setup.command == Command((package / "bin" / "provider").resolve(), ("--serve",))
    with pytest.raises(ValueError):
        ProviderSetup.from_manifest(_manifest(command=block))


@pytest.mark.parametrize(
    "manifest",
    [
        {"id": 3},
        {"providerApi": {"major": 2, "minMinor": 0}},
        {"providerApi": {"major": 1, "minMinor": True}},
        {"processScope": "machine"},
        {"connector": {"settings": {}}},
        {"connector": {"id": "fake", "settings": []}},
        {"capabilities": {"modes": {"major": 1}}},
    ],
)
def test_from_manifest_rejects_wrong_types(manifest):
    with pytest.raises(ValueError):
        ProviderSetup.from_manifest(_manifest(**manifest))


def test_resolve_command_rejects_escapes_and_unusable_files(tmp_path):
    package = _package(tmp_path)
    outside = tmp_path / "outside"
    outside.write_text("#!/bin/sh\n")
    outside.chmod(0o755)
    (package / "bin" / "link").symlink_to(outside)
    (package / "bin" / "inner").symlink_to(package / "bin" / "provider")
    (package / "bin" / "folder").mkdir()
    plain = package / "bin" / "plain"
    plain.write_text("data")
    plain.chmod(0o644)
    assert (
        resolve_command(package, {"executable": "bin/inner"}).executable
        == (package / "bin" / "provider").resolve()
    )
    for executable in (
        "bin/link",
        "../outside",
        "bin/../../outside",
        "bin/folder",
        "bin/plain",
        "bin/missing",
        str(outside),
    ):
        with pytest.raises(ValueError):
            resolve_command(package, {"executable": executable})
    with pytest.raises(ValueError):
        resolve_command(package, {"executable": "bin/provider", "args": [1]})
    with pytest.raises(ValueError):
        resolve_command(tmp_path / "absent", {"executable": "bin/provider"})


def test_connector_program_from_package_and_ref_wire(tmp_path):
    package = _package(tmp_path)
    program = ConnectorProgram.from_package("fake", package, {"executable": "bin/provider"})
    assert program.command.args == ()
    assert ConnectorRef("fake").wire() == {"id": "fake"}
    assert ConnectorRef("fake", {"a": 1}).wire() == {"id": "fake", "settings": {"a": 1}}
    with pytest.raises(ValueError):
        Command(Path("relative"))


def test_minimal_environment_has_exactly_the_least_keys(tmp_path):
    environment = minimal_environment(tmp_path)
    assert set(environment) == {"HOME", "USER", "LOGNAME", "PATH", "TMPDIR"}
    assert environment["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert environment["TMPDIR"] == str(tmp_path)
    assert environment["USER"] == environment["LOGNAME"]


# Isolation


def test_platform_isolation_warns_once_and_keeps_the_command(tmp_path, caplog):
    isolation = platform_isolation("darwin")
    assert isinstance(isolation, MacOSIsolation)
    command = Command(Path("/usr/bin/true"), ("a",))
    with caplog.at_level(logging.WARNING, logger="macpd.process.isolation"):
        assert isolation.isolate(command, {}, tmp_path) is command
        assert isolation.isolate(command, {}, tmp_path) is command
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "darwin" in warnings[0].getMessage()
    other = platform_isolation("linux")
    assert isinstance(other, Unisolated) and not isinstance(other, MacOSIsolation)
    assert other.platform == "linux"


# Channel


class ScriptedProcess:
    """An in-memory ManagedProcess whose stdout the test feeds."""

    def __init__(self):
        self.pid = os.getpid()
        self.started_at = datetime.now(timezone.utc)
        self.written = []
        self._stdout = asyncio.Queue()
        self.terminated = False

    def feed(self, data):
        self._stdout.put_nowait(data)

    def reply(self, body):
        self.feed(json.dumps({"jsonrpc": "2.0", **body}).encode() + b"\n")

    def eof(self):
        self._stdout.put_nowait(b"")

    def messages(self):
        return [json.loads(line) for line in b"".join(self.written).splitlines()]

    async def write(self, data):
        self.written.append(data)

    async def read_stdout(self, limit):
        return await self._stdout.get()

    async def read_stderr(self, limit):
        return b""

    async def wait(self):
        return 0

    async def terminate_group(self):
        self.terminated = True


class Harness:
    def __init__(self, max_message=1024, handler=None):
        self.process = ScriptedProcess()
        self.notifications = []
        self.failures = []
        self.handler = handler

        async def notification(method, params):
            self.notifications.append((method, params))
            if self.handler is not None:
                await self.handler(method, params)

        async def closed(failure):
            self.failures.append(failure.reason)

        self.channel = Channel(
            self.process, max_message=max_message, notification=notification, closed=closed
        )

    async def sent(self, count=1):
        for _ in range(200):
            if len(self.process.messages()) >= count:
                return self.process.messages()
            await asyncio.sleep(0.001)
        raise AssertionError("The channel wrote nothing")

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)


@asynchronous
async def test_channel_correlates_responses_split_across_chunks():
    harness = Harness()
    first = asyncio.create_task(harness.channel.request("a/one", {"x": 1}, 1))
    second = asyncio.create_task(harness.channel.request("a/two", {}, 1))
    messages = await harness.sent(2)
    assert messages[0] == {"jsonrpc": "2.0", "id": 1, "method": "a/one", "params": {"x": 1}}
    two = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"n": 2}}).encode()
    one = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"n": 1}}).encode()
    note = json.dumps({"jsonrpc": "2.0", "method": "x/note", "params": {"k": 1}}).encode()
    harness.process.feed(two[:5])
    harness.process.feed(two[5:] + b"\n" + note + b"\n" + one[:3])
    harness.process.feed(one[3:] + b"\n")
    assert await first == {"n": 1}
    assert await second == {"n": 2}
    assert harness.notifications == [("x/note", {"k": 1})]
    await harness.channel.close()
    assert harness.failures == []


@asynchronous
async def test_channel_remote_error_keeps_the_channel():
    harness = Harness()
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 1))
    await harness.sent()
    harness.process.reply(
        {"id": 1, "error": {"code": -32000, "message": "no", "data": {"reason": "busy"}}}
    )
    with pytest.raises(RemoteError) as raised:
        await pending
    assert (raised.value.code, raised.value.data) == (-32000, {"reason": "busy"})
    assert harness.channel.usable
    await harness.channel.close()


@asynchronous
async def test_channel_answers_incoming_requests_with_method_not_found():
    harness = Harness()
    harness.process.reply({"id": "x1", "method": "core/thing", "params": {}})
    messages = await harness.sent()
    assert messages == [
        {"jsonrpc": "2.0", "id": "x1", "error": {"code": -32601, "message": "Method not found"}}
    ]
    assert harness.notifications == []
    assert harness.channel.usable
    await harness.channel.close()


@pytest.mark.parametrize(
    "line",
    [
        b"not json",
        b'{"jsonrpc":"2.0","id":1,"result":{},"result":{}}',
        b'{"jsonrpc":"1.0","id":1,"result":{}}',
        b'{"jsonrpc":"2.0","id":7,"result":{}}',
        b'{"jsonrpc":"2.0","id":1,"result":{},"error":{"code":1,"message":"m"}}',
        b'{"jsonrpc":"2.0","id":1}',
        b'{"jsonrpc":"2.0","id":1,"result":[]}',
        b'{"jsonrpc":"2.0","id":1,"result":{},"extra":1}',
        b'{"jsonrpc":"2.0","id":1,"result":{"n":NaN}}',
        b'{"jsonrpc":"2.0","id":1,"result":{"s":"\\ud800"}}',
        b'{"jsonrpc":"2.0","method":"x","params":[]}',
    ],
)
@asynchronous
async def test_channel_fails_on_invalid_or_uncorrelated_lines(line):
    harness = Harness()
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 5))
    await harness.sent()
    harness.process.feed(line + b"\n")
    with pytest.raises(ChannelFailure) as raised:
        await pending
    assert raised.value.reason == "stream-invalid"
    await harness.settle()
    assert harness.failures == ["stream-invalid"]
    assert not harness.channel.usable
    with pytest.raises(ChannelFailure):
        await harness.channel.request("a/c", {}, 1)
    await harness.channel.close()


@asynchronous
async def test_channel_size_limit_for_incoming_lines():
    harness = Harness(max_message=64)
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 5))
    await harness.sent()
    harness.process.feed(b"x" * 40)
    await harness.settle()
    assert harness.channel.usable
    harness.process.feed(b"x" * 40)
    with pytest.raises(ChannelFailure) as raised:
        await pending
    assert raised.value.reason == "stream-invalid"
    await harness.settle()
    assert harness.failures == ["stream-invalid"]


@asynchronous
async def test_channel_size_limit_for_outgoing_messages_fails_only_that_call():
    harness = Harness(max_message=64)
    with pytest.raises(OversizeMessage):
        await harness.channel.request("a/b", {"text": "x" * 64}, 1)
    assert harness.channel.usable
    assert harness.process.written == []
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 1))
    messages = await harness.sent()
    harness.process.reply({"id": messages[0]["id"], "result": {}})
    assert await pending == {}
    await harness.channel.close()


@asynchronous
async def test_channel_timeout_fails_the_channel():
    harness = Harness()
    other = asyncio.create_task(harness.channel.request("a/slow", {}, 5))
    with pytest.raises(ChannelFailure) as raised:
        await harness.channel.request("a/b", {}, 0.01)
    assert raised.value.reason == "timeout"
    with pytest.raises(ChannelFailure) as raised:
        await other
    assert raised.value.reason == "timeout"
    await harness.settle()
    assert harness.failures == ["timeout"]


@asynchronous
async def test_channel_eof_fails_with_stream_invalid():
    harness = Harness()
    harness.process.eof()
    await harness.settle()
    assert harness.failures == ["stream-invalid"]


@asynchronous
async def test_channel_protocol_violation_in_a_handler_fails_the_channel():
    async def handler(method, params):
        if method == "bad":
            raise ProtocolViolation
        if method == "broken":
            raise RuntimeError("handler bug")

    harness = Harness(handler=handler)
    harness.process.reply({"method": "broken", "params": {}})
    harness.process.reply({"method": "good", "params": {}})
    await harness.settle()
    assert harness.channel.usable
    harness.process.reply({"method": "bad", "params": {}})
    await harness.settle()
    assert [method for method, _ in harness.notifications] == ["broken", "good", "bad"]
    assert harness.failures == ["stream-invalid"]


@asynchronous
async def test_channel_intentional_close_reports_no_failure():
    harness = Harness()
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 5))
    await harness.sent()
    await harness.channel.close()
    with pytest.raises(ChannelFailure):
        await pending
    harness.process.eof()
    await harness.settle()
    assert harness.failures == []
    assert not harness.channel.usable


@asynchronous
async def test_channel_drops_late_answers_to_cancelled_requests():
    harness = Harness()
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 5))
    await harness.sent()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    harness.process.reply({"id": 1, "result": {}})
    await harness.settle()
    assert harness.channel.usable
    assert harness.failures == []
    await harness.channel.close()


@asynchronous
async def test_channel_expired_request_keeps_the_channel_and_drops_its_late_answer():
    harness = Harness()
    with pytest.raises(RequestExpired):
        await harness.channel.request("ping", {}, 0.01, abandon_on_timeout=True)
    await harness.settle()
    assert harness.channel.usable
    assert harness.failures == []
    harness.process.reply({"id": 1, "result": {}})
    await harness.settle()
    assert harness.channel.usable
    assert harness.failures == []
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 1))
    await harness.sent(2)
    harness.process.reply({"id": 2, "result": {"n": 2}})
    assert await pending == {"n": 2}
    await harness.channel.close()


@asynchronous
async def test_channel_second_answer_to_an_expired_request_is_invalid():
    harness = Harness()
    with pytest.raises(RequestExpired):
        await harness.channel.request("ping", {}, 0.01, abandon_on_timeout=True)
    harness.process.reply({"id": 1, "result": {}})
    harness.process.reply({"id": 1, "result": {}})
    await harness.settle()
    assert harness.failures == ["stream-invalid"]
    assert not harness.channel.usable


@asynchronous
async def test_channel_fail_reports_once():
    harness = Harness()
    pending = asyncio.create_task(harness.channel.request("a/b", {}, 5))
    await harness.sent()
    harness.channel.fail("timeout")
    harness.channel.fail("stream-invalid")
    with pytest.raises(ChannelFailure) as raised:
        await pending
    assert raised.value.reason == "timeout"
    await harness.settle()
    assert harness.failures == ["timeout"]
    assert not harness.channel.usable
