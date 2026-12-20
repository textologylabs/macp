"""The session adapter served through the fake connector program."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from uuid import uuid4

import pytest
from conformance.connectors import ManagedTestHost, fake_setup

from macpd.process import ProcessHost, ProcessLimits, ProgramError, ProtocolViolation
from macpd.sessions.connector_client import (
    ConnectorSessions,
    decode_check,
    decode_event,
    decode_opened,
    decode_recovered,
)

_FIXTURES = json.loads(
    (Path(__file__).resolve().parents[2] / "contracts" / "v3" / "process-fixtures.json").read_text()
)
_QUICK = {"request_timeout": 5.0, "initialize_timeout": 5.0, "shutdown_timeout": 2.0}
_AT = "2030-01-01T00:00:00Z"


def asynchronous(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


def _fixtures(schema, valid):
    return [
        pytest.param(item["value"], id=item["name"])
        for item in _FIXTURES
        if item["schema"] == schema and item["valid"] is valid
    ]


def _spec(folder, name="example"):
    return {
        "id": f"ses_{uuid4().hex}",
        "name": name,
        "folder": folder,
        "profile": "neutral",
        "permissions": "ask",
        "model": None,
        "brief": None,
        "conversation": "direct-1",
    }


def _session(spec, opened):
    return {
        "spec": spec,
        "kind": "managed",
        "native_id": opened["native_id"],
        "state": "ready",
        "tool_version": None,
        "has_completed_turn": False,
    }


def _delivery(delivery_id="dlv-1", prompt="Please review the change."):
    return {
        "id": delivery_id,
        "frame": {"kind": "ask"},
        "prompt": prompt,
        "expires_at": datetime(2030, 1, 1, tzinfo=timezone.utc),
    }


class Sink:
    def __init__(self, error=None):
        self.events = []
        self.error = error

    async def __call__(self, event, /):
        self.events.append(event)
        if self.error is not None:
            raise self.error


class Run:
    def __init__(self, root, host, processes, sessions):
        self.root = root
        self.host = host
        self.processes = processes
        self.sessions = sessions
        self.lost = []

        async def listener(session_ids, reason):
            self.lost.append((session_ids, reason))

        processes.on_lost(listener)

    async def open(self, name="example"):
        spec = _spec(self.root / "project", name)
        client = self.sessions.client(spec)
        assert (await client.check())["state"] == "ready"
        opened = await client.open(spec)
        return client, _session(spec, opened)

    def program(self, session):
        program = self.processes.bound(session["spec"]["id"])
        assert program is not None
        return program

    async def state(self, session):
        return await self.program(session).request("fake/state", {})

    async def emit(self, session, delivery_id, kind, **fields):
        params = {"deliveryId": delivery_id, "kind": kind, "at": _AT, **fields}
        await self.program(session).request("fake/emit", params)


@asynccontextmanager
async def _running(tmp_path, **options):
    limits = ProcessLimits(**{**_QUICK, **options.pop("limits", {})})
    control = tmp_path / "control"
    control.mkdir(exist_ok=True)
    host = ManagedTestHost(tmp_path)
    processes = ProcessHost(
        host, fake_setup(control, limits=limits, **options), release=host.release
    )
    sessions = ConnectorSessions(processes, host)
    try:
        yield Run(tmp_path, host, processes, sessions)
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


# Wire shapes


@pytest.mark.parametrize("value", _fixtures("process/session-event", True))
def test_every_valid_session_event_fixture_decodes(value):
    session_id, event = decode_event(value["params"])
    raw = value["params"]["event"]
    assert session_id == value["params"]["sessionId"]
    assert (event["delivery_id"], event["seq"], event["kind"]) == (
        raw["deliveryId"],
        raw["seq"],
        raw["kind"],
    )
    assert event["at"] == datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    if raw["kind"] == "activity":
        assert (event["tool_kind"], event["title"]) == ("read", "Read README.md")
    elif raw["kind"] == "permission":
        assert event["expires_at"] == datetime(2026, 12, 7, 9, 10, tzinfo=timezone.utc)
        assert event["tool_call_id"] == "call-2"
        assert event["detail"] == {"command": "make test", "cwd": "/workspace/demo"}
    elif raw["kind"] == "permission-withdrawn":
        assert event["tool_call_id"] == "call-2"
    elif raw["kind"] == "usage":
        assert event["figures"] == {
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
            "context_tokens": 4100,
            "cost_usd": 0.02,
        }
    elif raw["kind"] == "ended" and "stopReason" in raw:
        assert event["stop_reason"] == "end_turn"


@pytest.mark.parametrize(
    "value",
    [
        param
        for param in _fixtures("process/session-event", False)
        # The extra request id is an envelope error, caught by the channel.
        if param.id != "process-event-with-request-id"
    ],
)
def test_invalid_session_event_fixtures_are_protocol_violations(value):
    with pytest.raises(ProtocolViolation):
        decode_event(value["params"])


_DECODERS = {
    "process/session-check-response": decode_check,
    "process/session-open-response": decode_opened,
    "process/session-recover-response": decode_recovered,
}


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        pytest.param(schema, item["value"], id=item["name"])
        for item in _FIXTURES
        for schema in _DECODERS
        if item["schema"] == schema and item["valid"]
    ],
)
def test_valid_answer_fixtures_decode(schema, value):
    result = value["result"]
    decoded = _DECODERS[schema](result)
    if schema == "process/session-check-response":
        assert decoded == {
            "state": result["state"],
            "tool_version": result["toolVersion"],
            "login": result["login"],
            "missing": tuple(result["missing"]),
            "reason": result["reason"],
            "detail": result["detail"],
        }
    else:
        assert decoded == {"native_id": result["nativeId"], "state": result["state"]}


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        pytest.param(schema, item["value"], id=item["name"])
        for item in _FIXTURES
        for schema in _DECODERS
        if item["schema"] == schema and not item["valid"]
    ],
)
def test_invalid_answer_fixtures_raise_stream_invalid(schema, value):
    with pytest.raises(ProgramError) as raised:
        _DECODERS[schema](value["result"])
    assert raised.value.code == "stream-invalid"


# Verbs against the fake connector


@asynchronous
async def test_verbs_round_trip_through_the_connector(tmp_path):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        session_id = session["spec"]["id"]
        assert session["native_id"] == f"fake-{session_id}"
        assert run.processes.wire_session(session_id)["nativeId"] == session["native_id"]
        sink = Sink()
        await client.deliver(session, _delivery(), sink)
        await run.emit(session, "dlv-1", "accepted")
        await run.emit(session, "dlv-1", "text", block="Looking now.")
        assert await client.interrupt(session, "dlv-1") is True
        await run.emit(session, "dlv-1", "ended", outcome="interrupted", stopReason="cancelled")
        assert [event["kind"] for event in sink.events] == ["accepted", "text", "ended"]
        assert [event["seq"] for event in sink.events] == [1, 2, 3]
        assert sink.events[1]["block"] == "Looking now."
        assert sink.events[2]["stop_reason"] == "cancelled"
        state = await run.state(session)
        assert state["opened"] == [session_id]
        assert state["deliveries"] == ["dlv-1"]
        assert state["interrupts"] == ["dlv-1"]
        turn = state["turns"]["dlv-1"]
        assert (turn["prompt"], turn["nativeId"], turn["cancelled"]) == (
            "Please review the change.",
            session["native_id"],
            True,
        )
        # The route is dropped once the delivery ended; later events go nowhere.
        await run.emit(session, "dlv-1", "text", block="Too late.")
        assert len(sink.events) == 3
        assert any("event dropped" in line for line in run.host.logs)

        recovered_sink = Sink()
        open_delivery = {"delivery": _delivery("dlv-2"), "last_sequence": 2}
        recovered = await client.recover(session, [open_delivery], recovered_sink)
        assert recovered == {"native_id": session["native_id"], "state": "ready"}
        assert (run.root / "control" / f"recovered-{session_id}").read_text() == recovered[
            "native_id"
        ]
        await run.emit(session, "dlv-2", "ended", outcome="failed", reason="service-restart")
        [event] = recovered_sink.events
        assert (event["seq"], event["reason"]) == (3, "service-restart")

        await client.close(session, forget=True)
        assert run.processes.bound(session_id) is None
        assert await client.interrupt(session, "dlv-2") is False
        program = run.processes.programs["connector:example-agent:fake"]
        state = await program.request("fake/state", {})
        assert state["closed"] == [{"sessionId": session_id, "forget": True}]
        assert run.lost == []


@asynchronous
async def test_set_permissions_reaches_the_connector_and_reports_its_failure(tmp_path):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        session_id = session["spec"]["id"]
        changed = {**session, "spec": {**session["spec"], "permissions": "allow-edits"}}
        await client.set_permissions(changed, "allow-edits")
        state = await run.state(session)
        assert state["levels"] == [{"sessionId": session_id, "permissions": "allow-edits"}]
        await run.program(session).request("fake/configure", {"permissionsError": "unsupported"})
        with pytest.raises(ProgramError) as raised:
            await client.set_permissions(session, "ask")
        assert raised.value.code == "unsupported"
        assert len((await run.state(session))["levels"]) == 1
        program = run.program(session)
        await client.close(session)
        # No bound program means no live native session to change.
        await client.set_permissions(session, "ask")
        assert len((await program.request("fake/state", {}))["levels"]) == 1


_KEEPALIVE = ("--capabilities", "keepalive=1.0")


@asynchronous
async def test_check_alive_asks_the_bound_program(tmp_path):
    async with _running(tmp_path, connector_args=_KEEPALIVE) as run:
        client, session = await run.open()
        session_id = session["spec"]["id"]
        assert await client.check_alive(session) == "alive"
        await run.program(session).request("fake/configure", {"liveness": "gone"})
        assert await client.check_alive(session) == "gone"
        state = await run.state(session)
        assert state["keepaliveChecks"] == [{"sessionId": session_id}] * 2
        assert state["deliveries"] == []
        await run.program(session).request("fake/configure", {"liveness": "sleeping"})
        with pytest.raises(ProgramError) as raised:
            await client.check_alive(session)
        assert raised.value.code == "stream-invalid"
        await run.program(session).request("fake/configure", {"keepaliveError": "busy"})
        with pytest.raises(ProgramError) as raised:
            await client.check_alive(session)
        assert raised.value.code == "busy"
        program = run.program(session)
        await client.close(session)
        # An unbound session has no program to ask, and none is started for it.
        assert await client.check_alive(session) is None
        assert len((await program.request("fake/state", {}))["keepaliveChecks"]) == 4


@asynchronous
async def test_check_alive_without_the_capability_is_none(tmp_path):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        program = run.program(session)
        assert "keepalive" not in program.capabilities
        assert await client.check_alive(session) is None
        # A program that claims the capability but lacks the method answers -32601.
        program.capabilities["keepalive"] = (1, 0)
        assert await client.check_alive(session) is None
        assert (await run.state(session))["keepaliveChecks"] == []


@asynchronous
async def test_blocked_check_and_failed_deliver(tmp_path):
    async with _running(tmp_path) as run:
        check = {
            "state": "blocked",
            "toolVersion": None,
            "login": None,
            "missing": ["example-agent"],
            "reason": "sign-in-needed",
            "detail": "Sign in first.",
        }
        (tmp_path / "control" / "check.json").write_text(json.dumps(check))
        client = run.sessions.client(_spec(tmp_path))
        assert await client.check() == {
            "state": "blocked",
            "tool_version": None,
            "login": None,
            "missing": ("example-agent",),
            "reason": "sign-in-needed",
            "detail": "Sign in first.",
        }
        (tmp_path / "control" / "check.json").unlink()
        client, session = await run.open()
        await run.program(session).request("fake/configure", {"deliverError": "busy"})
        with pytest.raises(ProgramError) as raised:
            await client.deliver(session, _delivery(), Sink())
        assert raised.value.code == "busy"
        assert run.sessions._deliveries == {}
        assert run.processes.bound(session["spec"]["id"]) is not None


@asynchronous
async def test_malformed_event_stops_the_program(tmp_path):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        program = run.program(session)
        sink = Sink()
        await client.deliver(session, _delivery(), sink)
        with pytest.raises(ProgramError) as raised:
            await run.emit(session, "dlv-1", "thinking", block="...")
        assert raised.value.code == "stream-invalid"
        await _wait(lambda: run.lost, "the lost report")
        assert run.lost == [(frozenset({session["spec"]["id"]}), "stream-invalid")]
        assert sink.events == []
        assert not program.available
        assert run.processes.bound(session["spec"]["id"]) is None
        assert run.sessions._deliveries == {}


@asynchronous
async def test_sink_errors_are_logged_and_the_program_stays_up(tmp_path):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        sink = Sink(error=RuntimeError("rejected"))
        await client.deliver(session, _delivery(), sink)
        await run.emit(session, "dlv-1", "accepted")
        await run.emit(session, "dlv-1", "text", block="Still here.")
        assert len(sink.events) == 2
        assert run.program(session).available
        assert any("event rejected" in line for line in run.host.logs)


# Permissions


async def _permission(run, client, session, sink, delivery_id):
    await client.deliver(session, _delivery(delivery_id), sink)
    await run.emit(
        session,
        delivery_id,
        "permission",
        id="perm-1",
        tool="Bash",
        summary="Run the tests",
        action="command",
        detail={"command": "make test", "extra": "ignored"},
        expiresAt=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        toolCallId="call-1",
        toolInput={"command": "make test"},
    )
    event = sink.events[-1]
    assert event["kind"] == "permission"
    assert event["detail"] == {"command": "make test"}
    assert event["tool_input"] == {"command": "make test"}
    return event["settle"]


@pytest.mark.parametrize(
    "decision",
    [{"decision": "allow", "remember": True}, {"decision": "deny", "message": "No"}, None],
    ids=["allow", "deny", "withdrawn"],
)
@asynchronous
async def test_permission_settle_reaches_the_connector(tmp_path, decision):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        settle = await _permission(run, client, session, Sink(), "dlv-1")
        await settle(decision)
        state = await run.state(session)
        assert state["turns"]["dlv-1"]["settlements"] == {"perm-1": decision}


@asynchronous
async def test_settle_after_program_loss_is_a_no_op(tmp_path):
    async with _running(tmp_path) as run:
        client, session = await run.open()
        settle = await _permission(run, client, session, Sink(), "dlv-1")
        with pytest.raises(ProgramError):
            await run.program(session).request("fake/misbehave", {"action": "crash"})
        await _wait(lambda: run.lost, "the lost report")
        await settle({"decision": "allow"})
        assert run.processes.programs == {}
        assert len(run.host.launches) == 1


# Reaping and rebinding


@asynchronous
async def test_reap_in_provider_scope_closes_only_that_session(tmp_path):
    async with _running(tmp_path) as run:
        _, first = await run.open("first")
        _, second = await run.open("second")
        program = run.program(first)
        assert run.program(second) is program
        await run.sessions.reap_session(first["spec"]["id"])
        assert run.processes.bound(first["spec"]["id"]) is None
        assert run.program(second) is program and program.available
        state = await run.state(second)
        assert state["closed"] == [{"sessionId": first["spec"]["id"], "forget": False}]
        assert run.lost == []


@asynchronous
async def test_reap_in_session_scope_stops_the_program(tmp_path):
    async with _running(tmp_path, scope="session") as run:
        _, first = await run.open("first")
        _, second = await run.open("second")
        program = run.program(first)
        assert program.key == f"session:{first['spec']['id']}"
        assert run.program(second) is not program
        await run.sessions.reap_session(first["spec"]["id"])
        assert not program.available
        assert program.key not in run.processes.programs
        assert run.program(second).available
        assert run.lost == []


@asynchronous
async def test_deliver_after_idle_stop_recovers_first(tmp_path):
    async with _running(tmp_path, limits={"idle_timeout": 0.2}) as run:
        client, session = await run.open()
        session_id = session["spec"]["id"]
        first = run.program(session)
        await run.sessions.reap_session(session_id)
        await _wait(lambda: not run.processes.programs, "the idle stop")
        assert not first.available
        sink = Sink()
        await client.deliver(session, _delivery(), sink)
        program = run.program(session)
        assert program.pid != first.pid
        state = await run.state(session)
        assert state["recoveries"] == [session_id]
        assert state["deliveries"] == ["dlv-1"]
        await run.emit(session, "dlv-1", "accepted")
        assert [event["kind"] for event in sink.events] == ["accepted"]
        assert run.lost == []


@pytest.mark.parametrize(
    ("answer", "completed", "kept"),
    [
        ({"state": "closed"}, False, False),
        ({"state": "away"}, False, False),
        ({"nativeId": "fake-other", "state": "ready"}, True, False),
        ({"nativeId": "fake-other", "state": "ready"}, False, True),
    ],
    ids=["closed", "away", "new-native-after-a-turn", "new-native-before-a-turn"],
)
@pytest.mark.parametrize("scope", ["provider", "session"])
@asynchronous
async def test_recover_keeps_only_an_answer_the_manager_accepts(
    tmp_path, scope, answer, completed, kept
):
    async with _running(tmp_path, scope=scope) as run:
        client, session = await run.open()
        session_id = session["spec"]["id"]
        session["has_completed_turn"] = completed
        program = run.program(session)
        answer = {"nativeId": session["native_id"], **answer}
        await program.request("fake/configure", {"recoverAnswer": answer})
        recovered = await client.recover(session, [], Sink())
        assert recovered == {"native_id": answer["nativeId"], "state": answer["state"]}
        assert (run.processes.bound(session_id) is program) is kept
        assert (session_id in run.sessions._sessions) is kept
        assert (session_id in run.host.credentials._by_session) is kept
        if kept:
            assert run.processes.wire_session(session_id)["nativeId"] == "fake-other"
        elif scope == "session":
            assert not program.available
            assert program.key not in run.processes.programs
        else:
            state = await program.request("fake/state", {})
            assert state["closed"] == [{"sessionId": session_id, "forget": False}]
        assert run.lost == []
