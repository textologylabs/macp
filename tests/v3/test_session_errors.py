"""Failure and race coverage for the managed adapter boundary."""

import asyncio
from datetime import timedelta
from functools import wraps

import pytest
from conformance.scenarios import _guide

from macpd.agentops import OperationError
from macpd.agentops.handler import active_delivery
from macpd.sessions.adapter import AdapterError
from macpd.store.wire import MAX_BODY


def asynchronous(scenario):
    @wraps(scenario)
    def run(*args, **kwargs):
        return asyncio.run(scenario(*args, **kwargs))

    return run


@asynchronous
async def test_permission_decision_cannot_allow_after_stop(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.permission(
        delivery,
        "review",
        tool="Bash",
        summary="Run a command",
        action="command",
        detail={"command": "echo sample", "cwd": str(managed.folder)},
        expires_at=managed.clock.now() + timedelta(minutes=30),
    )
    card = managed.store.row("SELECT id FROM permission_requests WHERE delivery = ?", delivery)

    await managed.manager.decide(managed.owner, card["id"], "allow")
    assert await managed.manager.stop(session["id"])
    await asyncio.sleep(0)

    assert managed.driver.turns[delivery].permission_settlements == {"review": None}


@asynchronous
async def test_unsupported_profile_refused_before_driver_check(managed, monkeypatch):
    session = await managed.open()

    async def unexpected_check():
        pytest.fail("A disallowed profile reached the driver")

    monkeypatch.setattr(managed.driver, "check", unexpected_check)
    with pytest.raises(AdapterError) as caught:
        await managed.manager.create(
            managed.owner,
            endpoint=session["endpoint"],
            conversation=session["conversation"],
            name="personal",
            folder=managed.folder,
            connector="macp.claude-code",
            profile="personal",
        )
    assert caught.value.code == "unsupported"


@asynchronous
async def test_open_os_error_records_safe_block_reason(managed, monkeypatch):
    async def failed_open(_):
        raise OSError("/private/sensitive-provider-path")

    monkeypatch.setattr(managed.driver, "open", failed_open)
    session = await managed.open()
    assert (session["state"], session["reason"], session["native_id"]) == (
        "blocked",
        "launch-failed",
        None,
    )
    assert "/private/sensitive-provider-path" not in session["detail"]


@asynchronous
async def test_deliver_os_error_fails_once_and_keeps_manual_retry(managed, monkeypatch):
    session = await managed.open()
    message = managed.ask(session)
    original = managed.driver.deliver

    async def failed_delivery(*_):
        raise OSError("private transport failure")

    monkeypatch.setattr(managed.driver, "deliver", failed_delivery)
    await managed.manager.pump()
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "launch-failed")
    assert managed.facts(row["id"]) == ["queued", "failed"]
    await managed.manager.pump()
    assert managed.delivery(message)["id"] == row["id"]

    monkeypatch.setattr(managed.driver, "deliver", original)
    retry = await managed.manager.retry(managed.owner, row["id"])
    await managed.manager.pump()
    assert [delivery["id"] for delivery in managed.driver.deliveries] == [retry["id"]]


@asynchronous
async def test_recover_os_error_does_not_block_other_sessions(managed, monkeypatch):
    first = await managed.open("first")
    second = await managed.open("second")
    original = managed.driver.recover
    recovered = []

    async def recover(session, open_deliveries, sink):
        session_id = session["spec"]["id"]
        recovered.append(session_id)
        if session_id == first["id"]:
            raise OSError("private recovery failure")
        return await original(session, open_deliveries, sink)

    monkeypatch.setattr(managed.driver, "recover", recover)
    await managed.manager.recover()

    assert set(recovered) == {first["id"], second["id"]}
    assert managed.session(first)["reason"] == "launch-failed"
    assert managed.session(second)["state"] == "ready"


@asynchronous
async def test_slow_setup_does_not_hold_the_manager_lock(managed, monkeypatch):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    waiting, release = asyncio.Event(), asyncio.Event()
    original = managed.driver.open

    async def slow_open(spec):
        waiting.set()
        await release.wait()
        return await original(spec)

    monkeypatch.setattr(managed.driver, "open", slow_open)
    opening = asyncio.create_task(managed.open("slow"))
    await waiting.wait()
    try:
        assert await asyncio.wait_for(managed.manager.stop(session["id"]), timeout=1)
        assert delivery in managed.driver.interrupts
    finally:
        release.set()
        await opening


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("usage", {}),
        ("ended", {}),
        (
            "permission",
            {
                "id": "call",
                "tool": None,
                "summary": "Edit a file",
                "action": "edit",
                "detail": [],
            },
        ),
    ],
)
@asynchronous
async def test_recovery_settles_malformed_journal_without_blocking_other_sessions(
    managed,
    kind,
    payload,
):
    first = await managed.open("first")
    second = await managed.open("second")
    malformed = managed.ask(first)
    await managed.manager.pump()
    broken = managed.delivery(malformed)["id"]
    await managed.driver.emit(broken, "accepted")
    intact = managed.ask(second)
    with managed.store.condition, managed.store.write():
        managed.ledger.record_adapter_event(
            broken,
            2,
            managed.clock.now().isoformat(),
            kind,
            {**payload, "expires_at": (managed.clock.now() + timedelta(minutes=30)).isoformat()},
        )

    await managed.restart()
    state = managed.delivery(malformed)
    assert (state["state"], state["failure"]) == ("failed", "stream-invalid")
    assert managed.ledger.pending_adapter_events(broken) == []
    assert [item["id"] for item in managed.driver.deliveries] == [managed.delivery(intact)["id"]]


@asynchronous
async def test_guide_first_use_proves_only_the_staged_version_and_stops_admission(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    assert active_delivery(managed.store, session["id"]) == delivery
    assert "guide.plan" in managed.manager.proofs.resolve(session["id"])["assumed"]

    await managed.op(session, delivery, "start_guide", _guide(), via="mcp")
    proof = managed.store.row(
        """SELECT tool_version, driver_version, result, source FROM capability_proofs
           WHERE capability = 'guide.plan'"""
    )
    assert tuple(proof) == (
        session["tool_version"],
        session["driver_version"],
        "proven",
        "first-use",
    )
    assert "guide.plan" not in managed.manager.proofs.resolve(session["id"])["assumed"]

    assert await managed.manager.stop(session["id"])
    assert active_delivery(managed.store, session["id"]) is None
    with pytest.raises(OperationError) as caught:
        await managed.op(session, delivery, "start_guide", _guide(), via="mcp")
    assert caught.value.code == "request_closed"


@asynchronous
async def test_late_permission_is_withdrawn_once_after_terminal(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    await managed.manager.stop(session["id"])
    managed.clock.advance(seconds=11)
    await managed.manager.pulse()

    observed = []

    async def settle(decision):
        observed.append(decision)

    event = {
        "delivery_id": delivery,
        "seq": 2,
        "at": managed.clock.now(),
        "kind": "permission",
        "id": "late",
        "tool": "Bash",
        "summary": "Run a command",
        "action": "command",
        "detail": {},
        "expires_at": managed.clock.now() + timedelta(minutes=30),
        "settle": settle,
    }
    sink = managed.driver.turns[delivery].sink
    await sink(event)
    await sink(event)
    await asyncio.sleep(0)

    assert observed == [None]
    assert not managed.store.rows("SELECT * FROM permission_requests WHERE delivery = ?", delivery)


@asynchronous
async def test_oversized_staged_guide_answer_fails_without_posting(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    await managed.op(session, delivery, "start_guide", _guide(), via="mcp")
    await managed.driver.emit(delivery, "text", block="x" * MAX_BODY)
    await managed.driver.emit(delivery, "ended", outcome="completed")

    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "stream-invalid")
    assert managed.replies(message) == []
    assert managed.ledger.pending_adapter_events(delivery) == []


@asynchronous
async def test_hard_deadline_fences_binding_without_waiting_for_pulse(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="Late response")
    managed.clock.advance(minutes=60)

    assert (
        active_delivery(managed.store, session["id"], clock=lambda: managed.clock.now().isoformat())
        is None
    )
    await managed.driver.emit(delivery, "ended", outcome="completed")
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "timeout")
    assert managed.replies(message) == []


@asynchronous
async def test_on_time_journaled_answer_settles_after_hard_deadline(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="Received before the deadline")
    managed.clock.advance(minutes=59)

    def fail_projection(phase):
        if phase == "ledger_before_commit":
            raise RuntimeError("projection interrupted")

    managed.store.fault = fail_projection
    with pytest.raises(RuntimeError, match="projection interrupted"):
        await managed.driver.emit(delivery, "ended", outcome="completed")
    managed.clock.advance(minutes=2)
    await managed.restart()

    assert managed.delivery(message)["state"] == "answered"
    assert len(managed.replies(message)) == 1


@asynchronous
async def test_remembered_edit_checks_native_single_target_and_discards_contents(managed):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")

    async def request_edit(name, path, native):
        await managed.driver.permission(
            delivery,
            name,
            tool="Write",
            summary="Edit a file",
            action="edit",
            detail={"path": path, "cwd": str(managed.folder)},
            tool_input=native,
            expires_at=managed.clock.now() + timedelta(minutes=30),
        )
        return managed.store.row(
            "SELECT * FROM permission_requests WHERE delivery = ? AND tool_call = ?", delivery, name
        )

    target = str(managed.folder / "output.txt")
    raw_content = "Raw file contents must not be journaled"
    first = await request_edit("first", target, {"file_path": target, "content": raw_content})
    assert first["suggested_rule"] is not None
    await managed.manager.decide(managed.owner, first["id"], "allow", remember=True)
    await asyncio.sleep(0)
    second = await request_edit("auto", target, {"file_path": target, "content": raw_content})
    assert second["state"] == "allowed"
    await asyncio.sleep(0)
    assert managed.driver.turns[delivery].permission_settlements["auto"]["decision"] == "allow"
    for row in managed.store.rows(
        "SELECT payload FROM native_turn_events WHERE delivery = ?", delivery
    ):
        assert raw_content.encode() not in row["payload"]

    protected = str(managed.folder / ".claude" / "settings.json")
    for name, path, native in (
        ("unproven", target, None),
        ("protected", protected, {"file_path": protected, "content": raw_content}),
        ("multiple", target, {"file_path": target, "content": raw_content, "extra_paths": ["two"]}),
    ):
        denied = await request_edit(name, path, native)
        assert denied["state"] == "pending"
        assert denied["suggested_rule"] is None
        await managed.manager.decide(managed.owner, denied["id"], "deny")


@asynchronous
async def test_stalled_interrupt_does_not_block_reaping(managed, monkeypatch):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def stalled_interrupt(*_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(managed.driver, "interrupt", stalled_interrupt)
    assert await asyncio.wait_for(managed.manager.stop(session["id"]), timeout=1)
    assert started.is_set()
    managed.clock.advance(seconds=11)
    await managed.manager.pulse()
    assert managed.host.reaps.count(session["id"]) == 1
    assert cancelled.is_set()
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("cancelled", "interrupted")


@asynchronous
async def test_independent_terminal_cancels_forwarder_before_grace(managed, monkeypatch):
    session = await managed.open()
    message = managed.ask(session)
    await managed.manager.pump()
    delivery = managed.delivery(message)["id"]
    await managed.driver.emit(delivery, "accepted")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def stalled_interrupt(*_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(managed.driver, "interrupt", stalled_interrupt)
    assert await managed.manager.stop(session["id"])
    await asyncio.wait_for(started.wait(), timeout=1)
    forwarder = managed.manager._interrupting[delivery]
    await asyncio.create_task(managed.driver.emit(delivery, "ended", outcome="interrupted"))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(forwarder, timeout=1)

    assert cancelled.is_set()
    assert delivery not in managed.manager._interrupting
    assert managed.host.reaps == []
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("cancelled", "interrupted")
