"""The process host with real fake-connector processes under a real ManagedHost."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from uuid import uuid4

import pytest
from conformance.connectors import (
    ManagedTestHost,
    fake_command,
    fake_manifest,
    fake_provider_command,
    fake_setup,
)
from jsonschema import Draft202012Validator, FormatChecker

from macpd.process import (
    Command,
    ConnectorRef,
    MethodNotFound,
    ProcessHost,
    ProcessLimits,
    ProgramError,
    ProtocolViolation,
    RemoteError,
    minimal_environment,
)
from macpd.process.host import _fresh, _remote
from macpd.sessions.connector_client import ConnectorSessions

_SCHEMAS = Path(__file__).resolve().parents[2] / "contracts" / "v3" / "schemas"
_ENVIRONMENT = {"HOME", "USER", "LOGNAME", "PATH", "TMPDIR"}
_CONNECTOR = "connector:example-agent:fake"
_QUICK = {"request_timeout": 5.0, "initialize_timeout": 5.0, "shutdown_timeout": 2.0}
_PINGS = {"ping_interval": 0.05, "ping_timeout": 0.2, "ping_misses": 2}


def asynchronous(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


def _session_id():
    return f"ses_{uuid4().hex}"


def _spec(session_id, folder):
    return {
        "id": session_id,
        "name": "example",
        "folder": folder,
        "profile": "neutral",
        "permissions": "ask",
        "model": None,
        "brief": None,
        "conversation": None,
    }


def _session(session_id, folder):
    spec = _spec(session_id, folder)
    return {
        "spec": {**spec, "folder": str(folder)},
        "kind": "managed",
        "nativeId": f"fake-{session_id}",
        "state": "ready",
        "toolVersion": None,
        "hasCompletedTurn": False,
    }


def _delivery(delivery_id):
    return {
        "id": delivery_id,
        "frame": {"kind": "request"},
        "prompt": "Please review this message.",
        "expiresAt": "2030-01-01T00:00:00Z",
    }


class Run:
    def __init__(self, root, processes, host):
        self.root = root
        self.processes = processes
        self.host = host
        self.lost = []

        async def listener(session_ids, reason):
            self.lost.append((session_ids, reason))

        processes.on_lost(listener)

    async def connector(self, session_id=None):
        ref = self.processes.setup.provider.connector
        return await self.processes.connector_program(ref, session_id or _session_id())

    async def wait_lost(self, count=1):
        await _wait(lambda: len(self.lost) >= count, "a lost report")


@asynccontextmanager
async def _running(tmp_path, isolation=None, **options):
    limits = ProcessLimits(**{**_QUICK, **options.pop("limits", {})})
    control = tmp_path / "control"
    control.mkdir(exist_ok=True)
    host = ManagedTestHost(tmp_path)
    setup = fake_setup(control, limits=limits, **options)
    processes = ProcessHost(host, setup, release=host.release, isolation=isolation)
    try:
        yield Run(tmp_path, processes, host)
    finally:
        await processes.close()
        await host.close()


async def _wait(condition, description, timeout=5):
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(poll(), timeout)
    except asyncio.TimeoutError:
        raise AssertionError(f"Timed out waiting for {description}") from None


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _gone(pid):
    await _wait(lambda: not _alive(pid), f"process {pid} to exit")


# Starting


@asynchronous
async def test_start_applies_least_privilege_and_keeps_the_token_private(tmp_path):
    async with _running(tmp_path) as run:
        program = await run.connector()
        state = await program.request("fake/state", {})
        scratch = run.host.scratch(_CONNECTOR)
        assert program.key == _CONNECTOR
        assert program.role == "connector"
        assert program.available
        assert program.interfaces == {"session"}
        assert state["pid"] == program.pid
        assert Path(state["cwd"]).resolve() == scratch.resolve()
        # The child interpreter may add keys to its own environment after exec: LC_CTYPE
        # from locale coercion (PEP 538), and __CF_USER_TEXT_ENCODING on macOS when the
        # interpreter links CoreFoundation (python.org framework builds, Homebrew).
        environ = dict(state["environ"])
        environ.pop("LC_CTYPE", None)
        environ.pop("__CF_USER_TEXT_ENCODING", None)
        assert set(environ) == _ENVIRONMENT
        assert environ == minimal_environment(scratch)
        token = program._token
        assert len(token) >= 32
        assert token not in json.dumps(state["argv"])
        assert token not in json.dumps(state["environ"])
        assert token not in repr(program)
        assert all(token not in line for line in run.host.logs)
        [(key, _, _, cwd, env)] = run.host.launches
        assert (key, cwd, env) == (_CONNECTOR, scratch, minimal_environment(scratch))
        # A burst of diagnostics on stderr is drained without blocking the channel.
        assert await program.request("fake/misbehave", {"action": "stderr"}) == {}
        assert (await program.request("fake/state", {}))["pid"] == program.pid


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (("--protocol", "2.0"), "update-needed"),
        (("--protocol", "1.1"), "update-needed"),
        (("--interfaces", "provider"), "launch-failed"),
        (("--hang-initialize",), "launch-failed"),
        (("--exit-initialize",), "launch-failed"),
    ],
    ids=["major", "minor", "interface", "hang", "exit"],
)
@asynchronous
async def test_failed_handshake_leaves_the_program_unavailable(tmp_path, args, reason):
    options = {"connector_args": args, "limits": {"initialize_timeout": 0.5}}
    async with _running(tmp_path, **options) as run:
        with pytest.raises(ProgramError) as raised:
            await run.connector()
        assert raised.value.code == reason
        assert run.processes.programs == {}
        assert len(run.host.launches) == 1
        await _wait(lambda: not run.host.managed._processes, "the process to be reaped")
    assert run.lost == []


@pytest.mark.parametrize(
    ("offered", "manifest", "reason"),
    [
        ("modes=2.0", {"capabilities": {"modes": {"major": 1, "minor": 0}}}, "launch-failed"),
        ("", {"capabilities": {"modes": {"major": 1, "minor": 0}}}, "launch-failed"),
        ("modes=1.0", {"providerApi": {"major": 1, "minMinor": 1}}, "update-needed"),
    ],
    ids=["major", "missing", "min-minor"],
)
@asynchronous
async def test_provider_program_must_match_its_manifest(tmp_path, offered, manifest, reason):
    command = fake_provider_command("--capabilities", offered)
    async with _running(tmp_path, provider_command=command, manifest=manifest) as run:
        with pytest.raises(ProgramError) as raised:
            await run.processes.provider_program()
        assert raised.value.code == reason
        assert run.processes.programs == {}


@asynchronous
async def test_provider_program_answers_provider_connector(tmp_path):
    settings = {"control": str(tmp_path / "control"), "variant": "b"}
    manifest = {"capabilities": {"modes": {"major": 1, "minor": 0}}}
    command = fake_provider_command("--capabilities", "modes=1.4", settings=settings)
    async with _running(tmp_path, provider_command=command, manifest=manifest) as run:
        ref = await run.processes.connector_ref(_spec(_session_id(), tmp_path))
        assert ref == ConnectorRef("fake", settings)
        provider = run.processes.programs["provider:example-agent"]
        assert provider.role == "provider"
        assert provider.interfaces == {"provider"}
        assert provider.capabilities == {"modes": (1, 4)}
        connector = await run.processes.connector_program(ref, _session_id())
        assert connector.pid != provider.pid
        assert len(run.host.launches) == 2


@asynchronous
async def test_manifest_connector_without_a_provider_program(tmp_path):
    async with _running(tmp_path) as run:
        ref = await run.processes.connector_ref(_spec(_session_id(), tmp_path))
        assert ref == ConnectorRef("fake", {"control": str(tmp_path / "control")})
        with pytest.raises(ProgramError) as raised:
            await run.processes.provider_program()
        assert raised.value.code == "unsupported"
        with pytest.raises(ProgramError) as raised:
            await run.processes.connector_program(ConnectorRef("other"), _session_id())
        assert raised.value.code == "not-installed"
        assert run.host.launches == []


@asynchronous
async def test_host_launches_the_command_returned_by_isolation(tmp_path):
    class Recording:
        def __init__(self):
            self.calls = []

        def isolate(self, command, environment, scratch):
            self.calls.append((command, dict(environment), scratch))
            return Command(command.executable, (*command.args, "--capabilities", "isolated=1.0"))

    isolation = Recording()
    async with _running(tmp_path, isolation=isolation) as run:
        program = await run.connector()
        scratch = run.host.scratch(_CONNECTOR)
        [(command, environment, given)] = isolation.calls
        assert command == fake_command()
        assert (environment, given) == (minimal_environment(scratch), scratch)
        assert program.capabilities == {"isolated": (1, 0)}
        assert run.host.launches[0][2][-2:] == ("--capabilities", "isolated=1.0")


# Scope and binding


@pytest.mark.parametrize(
    ("detail", "kept"),
    [("Busy right now.", True), ("x" * 512, True), ("x" * 513, False), ("", False), (7, False)],
)
def test_program_error_detail_keeps_the_contract_bound(detail, kept):
    error = _remote(RemoteError(-32000, "Session failure", {"reason": "busy", "detail": detail}))
    assert error.code == "busy"
    assert error.detail == (detail if kept else ProgramError("busy").detail)


@asynchronous
async def test_provider_scope_shares_one_process(tmp_path):
    async with _running(tmp_path) as run:
        first = await run.connector()
        second = await run.connector()
        assert first is second
        assert len(run.host.launches) == 1


@asynchronous
async def test_provider_scope_keeps_the_first_connector_settings(tmp_path):
    async with _running(tmp_path) as run:
        first = await run.connector()
        settings = {**run.processes.setup.provider.connector.settings, "variant": "other"}
        other = await run.processes.connector_program(ConnectorRef("fake", settings), _session_id())
        assert other is first
        assert len(run.host.launches) == 1
        assert any("kept its first connector settings" in line for line in run.host.logs)
        assert not any("variant" in line for line in run.host.logs)


@asynchronous
async def test_session_scope_starts_one_process_per_session(tmp_path):
    async with _running(tmp_path, scope="session") as run:
        one, two = _session_id(), _session_id()
        first = await run.connector(one)
        second = await run.connector(two)
        assert (first.key, second.key) == (f"session:{one}", f"session:{two}")
        assert first.pid != second.pid
        assert await run.connector(one) is first
        assert len(run.host.launches) == 2
        state = await first.request("fake/state", {})
        assert Path(state["cwd"]).resolve() == run.host.scratch(f"session:{one}").resolve()


@asynchronous
async def test_bindings(tmp_path):
    async with _running(tmp_path) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        wire = _session(session_id, tmp_path)
        assert run.processes.bound(session_id) is None
        run.processes.bind(session_id, program, wire)
        assert run.processes.bound(session_id) is program
        assert run.processes.wire_session(session_id) is wire
        run.processes.unbind(session_id)
        assert run.processes.bound(session_id) is None
        assert run.processes.wire_session(session_id) is None


# Failures


@asynchronous
async def test_remote_errors_do_not_stop_the_program(tmp_path):
    async with _running(tmp_path) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        with pytest.raises(MethodNotFound) as raised:
            await program.request("capability/modes/list", {"sessionId": session_id})
        assert raised.value.code == "unsupported"
        await program.request("fake/configure", {"deliverError": "busy"})
        params = {"session": _session(session_id, tmp_path), "delivery": _delivery("d1")}
        with pytest.raises(ProgramError) as raised:
            await program.request("session/deliver", params)
        assert raised.value.code == "busy"
        with pytest.raises(ProgramError) as raised:
            await program.request("fake/emit", {"deliveryId": "unknown", "kind": "text"})
        assert raised.value.code == "stream-invalid"
        assert program.available
        assert (await program.request("fake/state", {}))["pid"] == program.pid
        assert run.lost == []


@asynchronous
async def test_request_timeout_stops_the_program_and_reports_lost_sessions(tmp_path):
    async with _running(tmp_path) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        run.processes.bind(session_id, program, _session(session_id, tmp_path))
        await program.request("fake/configure", {"hang": ["session/check"]})
        with pytest.raises(ProgramError) as raised:
            await program.request("session/check", {}, timeout=0.3)
        assert raised.value.code == "timeout"
        await run.wait_lost()
        assert run.lost == [(frozenset({session_id}), "timeout")]
        assert not program.available
        assert run.processes.bound(session_id) is None
        await _gone(program.pid)
        restarted = await run.connector(session_id)
        assert restarted.pid != program.pid
        assert restarted.available


@pytest.mark.parametrize(
    "misbehaviour",
    [{"action": "crash"}, {"action": "garbage"}, {"action": "oversize", "size": 100_000}],
    ids=["crash", "garbage", "oversize"],
)
@asynchronous
async def test_stream_failures_stop_the_program_and_fail_pending_requests(tmp_path, misbehaviour):
    async with _running(tmp_path, limits={"max_message": 64 * 1024}) as run:
        one, two = _session_id(), _session_id()
        program = await run.connector(one)
        run.processes.bind(one, program, _session(one, tmp_path))
        run.processes.bind(two, program, _session(two, tmp_path))
        await program.request("fake/configure", {"hang": ["session/check"]})
        pending = asyncio.create_task(program.request("session/check", {}))
        with pytest.raises(ProgramError) as raised:
            await program.request("fake/misbehave", misbehaviour)
        assert raised.value.code == "stream-invalid"
        with pytest.raises(ProgramError) as raised:
            await pending
        assert raised.value.code == "stream-invalid"
        await run.wait_lost()
        assert run.lost == [(frozenset({one, two}), "stream-invalid")]
        await _gone(program.pid)
        with pytest.raises(ProgramError):
            await program.request("fake/state", {})
        restarted = await run.connector(one)
        assert restarted.pid != program.pid
        assert len(run.host.launches) == 2


@asynchronous
async def test_restart_backoff_after_a_failed_start(tmp_path):
    options = {"connector_args": ("--exit-initialize",), "limits": {"restart_backoff": 0.5}}
    async with _running(tmp_path, **options) as run:
        with pytest.raises(ProgramError):
            await run.connector()
        with pytest.raises(ProgramError) as raised:
            await run.connector()
        assert raised.value.code == "launch-failed"
        assert len(run.host.launches) == 1
        await asyncio.sleep(0.6)
        with pytest.raises(ProgramError):
            await run.connector()
        assert len(run.host.launches) == 2


# Notifications


@asynchronous
async def test_notifications_reach_their_handler_before_the_answer(tmp_path):
    async with _running(tmp_path) as run:
        received = []

        async def handler(program, params):
            received.append((program, params))
            if params["event"]["kind"] == "usage":
                raise ProtocolViolation

        run.processes.on_notification("session/event", handler)
        session_id = _session_id()
        program = await run.connector(session_id)
        run.processes.bind(session_id, program, _session(session_id, tmp_path))
        params = {"session": _session(session_id, tmp_path), "delivery": _delivery("d1")}
        assert await program.request("session/deliver", params) == {}
        emit = {"deliveryId": "d1", "kind": "text", "block": "Hello", "at": "2030-01-01T00:00:00Z"}
        assert await program.request("fake/emit", emit) == {}
        assert received == [
            (
                program,
                {
                    "sessionId": session_id,
                    "event": {
                        "deliveryId": "d1",
                        "seq": 1,
                        "at": "2030-01-01T00:00:00Z",
                        "kind": "text",
                        "block": "Hello",
                    },
                },
            )
        ]
        # A handler that rejects a notification as malformed stops the program.
        with pytest.raises(ProgramError):
            await program.request("fake/emit", {"deliveryId": "d1", "kind": "usage"})
        await run.wait_lost()
        assert run.lost == [(frozenset({session_id}), "stream-invalid")]


# Stopping


@asynchronous
async def test_idle_program_stops_without_a_lost_report_and_restarts(tmp_path):
    async with _running(tmp_path, limits={"idle_timeout": 0.3}) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        run.processes.bind(session_id, program, _session(session_id, tmp_path))
        await asyncio.sleep(0.5)
        assert program.available
        run.processes.unbind(session_id)
        await _wait(lambda: not program.available, "the idle stop")
        await _gone(program.pid)
        await _wait(lambda: run.processes.programs == {}, "the idle program to be dropped")
        restarted = await run.connector(session_id)
        assert restarted.pid != program.pid
        assert run.lost == []


@asynchronous
async def test_idle_stop_spares_a_program_used_after_its_timer_fired(tmp_path):
    async with _running(tmp_path, limits={"idle_timeout": 0.3}) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        # Fire the idle timer now, and use the program before the scheduled stop runs.
        run.processes._idle.pop(program.key).cancel()
        run.processes._idle_expired(program)
        assert await run.connector(session_id) is program
        run.processes.bind(session_id, program, _session(session_id, tmp_path))
        await asyncio.gather(*run.processes._tasks)
        assert program.available
        assert (await program.request("fake/state", {}))["pid"] == program.pid
        assert run.lost == []


# Keepalive


def test_fresh_pong_echoes_the_ping_and_carries_an_answer_time():
    sent_at = "2026-12-01T10:00:00.000Z"
    answer = {"pingId": "ping-1-ab", "sentAt": sent_at, "answeredAt": "2026-12-01T10:00:01.000Z"}
    assert _fresh(answer, "ping-1-ab", sent_at)
    assert not _fresh({**answer, "pingId": "ping-0-ab"}, "ping-1-ab", sent_at)
    assert not _fresh({**answer, "sentAt": "2026-12-01T09:00:00.000Z"}, "ping-1-ab", sent_at)
    assert not _fresh({**answer, "answeredAt": ""}, "ping-1-ab", sent_at)
    assert not _fresh({**answer, "answeredAt": 1}, "ping-1-ab", sent_at)
    without = {key: value for key, value in answer.items() if key != "answeredAt"}
    assert not _fresh(without, "ping-1-ab", sent_at)


@asynchronous
async def test_fresh_pongs_keep_the_program_available_without_starting_a_turn(tmp_path):
    async with _running(tmp_path, limits=_PINGS) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        run.processes.bind(session_id, program, _session(session_id, tmp_path))

        async def pings():
            return (await program.request("fake/state", {}))["pings"]

        for _ in range(500):
            if len(await pings()) >= 3:
                break
            await asyncio.sleep(0.01)
        state = await program.request("fake/state", {})
        assert len(state["pings"]) >= 3
        assert len({ping["pingId"] for ping in state["pings"]}) == len(state["pings"])
        assert state["deliveries"] == []
        assert program.available
        assert program.missed_pongs == 0
        assert program.last_pong is not None
        assert run.lost == []


@asynchronous
async def test_pings_are_not_activity_so_an_unused_program_still_stops(tmp_path):
    async with _running(tmp_path, limits={**_PINGS, "idle_timeout": 0.3}) as run:
        program = await run.connector()
        await _wait(lambda: program.last_pong is not None, "a fresh pong")
        await _wait(lambda: not program.available, "the idle stop")
        await _gone(program.pid)
        assert program.reason == "app-quit"
        assert run.lost == []


async def _stops_on_missed_pongs(tmp_path, configure):
    async with _running(tmp_path, limits=_PINGS) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        run.processes.bind(session_id, program, _session(session_id, tmp_path))
        await program.request("fake/configure", configure)
        await run.wait_lost()
        assert run.lost == [(frozenset({session_id}), "timeout")]
        assert not program.available
        assert program.reason == "timeout"
        assert program.missed_pongs == 2
        assert run.processes.bound(session_id) is None
        await _gone(program.pid)
        assert any("Program stopped answering keepalives" in line for line in run.host.logs)
        restarted = await run.connector(session_id)
        assert restarted.pid != program.pid
        assert restarted.available


@asynchronous
async def test_silent_pongs_stop_the_program_with_timeout(tmp_path):
    await _stops_on_missed_pongs(tmp_path, {"hang": ["ping"]})


@pytest.mark.parametrize("answer", ["stale", "mismatch"])
@asynchronous
async def test_stale_or_mismatched_pongs_stop_the_program_with_timeout(tmp_path, answer):
    await _stops_on_missed_pongs(tmp_path, {"pingAnswer": answer})


@asynchronous
async def test_close_stops_programs_without_lost_reports_and_refuses_starts(tmp_path):
    async with _running(tmp_path) as run:
        session_id = _session_id()
        program = await run.connector(session_id)
        run.processes.bind(session_id, program, _session(session_id, tmp_path))
        await run.processes.close()
        assert not program.available
        await _gone(program.pid)
        assert run.processes.bound(session_id) is None
        with pytest.raises(ProgramError) as raised:
            await run.connector(session_id)
        assert raised.value.code == "app-quit"
        assert run.lost == []


# Contract agreement


def _validator(name):
    schema = json.loads((_SCHEMAS / "process" / f"{name}.json").read_text())
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _schema_name(method):
    return method.replace("/", "-").replace("_", "-")


def test_fake_manifest_is_a_valid_provider_manifest(tmp_path):
    schema = json.loads((_SCHEMAS / "provider-manifest.json").read_text())
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    validator.validate(fake_manifest())
    validator.validate(fake_manifest(control=tmp_path, processScope="session"))


def _client_delivery(delivery_id):
    return {
        "id": delivery_id,
        "frame": {"kind": "request"},
        "prompt": "Please review this message.",
        "expires_at": datetime(2030, 1, 1, tzinfo=timezone.utc),
    }


def _initialize(trace):
    (message,) = [
        message
        for message in map(json.loads, trace.read_text().splitlines())
        if message.get("method") == "initialize"
    ]
    _validator("initialize-request").validate(message)
    return message["params"]


@asynchronous
async def test_connector_initialize_carries_the_recorded_programs(tmp_path):
    recorded = {
        "example-agent-acp": tmp_path / "bin" / "example-agent-acp",
        "example-agent": tmp_path / "bin" / "example-agent",
    }
    command = fake_provider_command("--trace", settings={"control": str(tmp_path / "control")})
    async with _running(
        tmp_path, connector_args=("--trace",), provider_command=command, programs=recorded
    ) as run:
        ref = await run.processes.connector_ref(_spec(_session_id(), tmp_path))
        program = await run.processes.connector_program(ref, _session_id())
        await run.processes.stop(program)
        params = _initialize(run.host.scratch(_CONNECTOR) / "trace.jsonl")
        provider = _initialize(run.host.scratch("provider:example-agent") / "trace.jsonl")
    assert params["programs"] == {name: str(path) for name, path in sorted(recorded.items())}
    assert list(params["programs"]) == sorted(recorded)
    assert "programs" not in provider


@pytest.mark.parametrize("programs", [{}, None])
@asynchronous
async def test_connector_initialize_omits_programs_when_none_are_recorded(tmp_path, programs):
    async with _running(tmp_path, connector_args=("--trace",), programs=programs) as run:
        await run.processes.stop(await run.connector())
        params = _initialize(run.host.scratch(_CONNECTOR) / "trace.jsonl")
    assert "programs" not in params


@asynchronous
async def test_failing_program_records_still_start_the_connector(tmp_path):
    calls = []

    def unavailable():
        calls.append(True)
        raise OSError("store closed")

    async with _running(tmp_path, connector_args=("--trace",), programs=unavailable) as run:
        program = await run.connector()
        assert program.available
        await run.processes.stop(program)
        params = _initialize(run.host.scratch(_CONNECTOR) / "trace.jsonl")
        await run.connector()
    assert "programs" not in params
    assert len(calls) == 2
    assert any(log.startswith("Program records unavailable") for log in run.host.logs)


@asynchronous
async def test_a_changed_program_record_stops_every_start_with_its_reason(tmp_path):
    def changed():
        raise ProgramError("program-changed")

    async with _running(tmp_path, programs=changed) as run:
        for _ in range(2):
            # The restart backoff does not hide the reason behind launch-failed.
            with pytest.raises(ProgramError) as raised:
                await run.connector()
            assert raised.value.code == "program-changed"
            assert "changed since it was recorded" in raised.value.detail
        assert run.host.launches == []


@asynchronous
async def test_recorded_wire_trace_matches_the_process_schemas(tmp_path):
    """Session messages come from SessionClient, so its encoders are held to the schemas."""
    async with _running(
        tmp_path,
        connector_args=("--trace", "--capabilities", "keepalive=1.0"),
        limits={"ping_interval": 0.05},
    ) as run:
        sessions = ConnectorSessions(run.processes, run.host)
        session_id = _session_id()
        spec = _spec(session_id, tmp_path)
        client = sessions.client(spec)
        received = []

        async def sink(event, /):
            received.append(event)

        await client.check()
        opened = await client.open(spec)
        session = {
            "spec": spec,
            "kind": "managed",
            "native_id": opened["native_id"],
            "state": "ready",
            "tool_version": None,
            "has_completed_turn": False,
        }
        program = run.processes.bound(session_id)
        assert program is not None
        assert await client.check_alive(session) == "alive"
        await _wait(lambda: program.last_pong is not None, "a fresh pong")
        await client.deliver(session, _client_delivery("d1"), sink)
        events = [
            {"kind": "accepted"},
            {"kind": "text", "block": "Working on it."},
            {"kind": "activity", "id": "call-1", "origin": "external", "status": "started"},
            {
                "kind": "permission",
                "id": "perm-1",
                "tool": "Bash",
                "summary": "Run a command",
                "action": "command",
                "detail": {"command": "ls"},
                "expiresAt": "2030-01-01T00:00:00Z",
            },
            {"kind": "permission-withdrawn", "toolCallId": "call-1"},
            {
                "kind": "usage",
                "figures": {
                    "inputTokens": 1,
                    "outputTokens": 2,
                    "cacheReadTokens": None,
                    "cacheWriteTokens": None,
                    "contextTokens": None,
                    "costUsd": None,
                },
                "source": "fake",
                "scope": "turn",
            },
        ]
        for event in events:
            await program.request("fake/emit", {"deliveryId": "d1", **event})
        (permission,) = [event for event in received if event["kind"] == "permission"]
        await permission["settle"]({"decision": "allow"})
        assert await client.interrupt(session, "d1") in {True, False}
        await program.request(
            "fake/emit", {"deliveryId": "d1", "kind": "ended", "outcome": "completed"}
        )
        await client.recover(
            session, [{"delivery": _client_delivery("d2"), "last_sequence": 0}], sink
        )
        await client.close(session)
        with pytest.raises(MethodNotFound):
            await program.request("capability/modes/list", {"sessionId": session_id})
        await program.request("fake/configure", {"deliverError": "busy"})
        with pytest.raises(ProgramError):
            await client.deliver(session, _client_delivery("d3"), sink)
        await run.processes.stop(program)
        trace = run.host.scratch(_CONNECTOR) / "trace.jsonl"
        lines = [json.loads(line) for line in trace.read_text().splitlines()]
        events.append({"kind": "ended"})
    methods = {}
    checked = []
    for message in lines:
        if "method" in message:
            method = message["method"]
            if "id" in message:
                methods[message["id"]] = method
                name = f"{_schema_name(method)}-request"
            else:
                name = _schema_name(method)
        else:
            method = methods[message["id"]]
            name = "error-response" if "error" in message else f"{_schema_name(method)}-response"
        if method.startswith("fake/"):
            continue
        _validator(name).validate(message)
        checked.append(name)
    assert set(checked) >= {
        "initialize-request",
        "initialize-response",
        "session-check-request",
        "session-check-response",
        "session-open-request",
        "session-open-response",
        "session-deliver-request",
        "session-deliver-response",
        "session-event",
        "session-settle-permission-request",
        "session-settle-permission-response",
        "session-interrupt-request",
        "session-interrupt-response",
        "session-recover-request",
        "session-recover-response",
        "session-close-request",
        "session-close-response",
        "capability-modes-list-request",
        "capability-keepalive-check-request",
        "capability-keepalive-check-response",
        "ping-request",
        "ping-response",
        "error-response",
        "shutdown-request",
        "shutdown-response",
    }
    assert checked.count("session-event") == len(events)
