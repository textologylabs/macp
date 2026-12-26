"""Manager integration at the public adapter and durable ledger boundaries."""

import asyncio
import json
from datetime import timedelta
from functools import wraps

import pytest

from macpd.store.wire import WireError


def asynchronous(scenario):
    @wraps(scenario)
    def run(*args, **kwargs):
        return asyncio.run(scenario(*args, **kwargs))

    return run


async def dispatch(case, session, text="Please review this message."):
    message = case.ask(session, text)
    await case.manager.pump()
    return message, case.delivery(message)["id"]


async def finish(case, delivery, text="Done"):
    await case.driver.emit(delivery, "accepted")
    await case.driver.emit(delivery, "text", block=text)
    await case.driver.emit(delivery, "ended", outcome="completed")


async def card(case, delivery, name):
    await case.driver.permission(
        delivery,
        name,
        tool_call_id=f"tool-{name}",
        tool="Bash",
        summary="Run a command",
        action="command",
        detail={"command": "echo sample", "cwd": str(case.folder)},
        expires_at=case.clock.now() + timedelta(hours=2),
    )


@asynchronous
async def test_global_capacity_and_per_session_fifo(managed):
    sessions = [await managed.open(f"agent-{n}") for n in range(4)]
    messages = [managed.ask(session, f"First request {n}") for n, session in enumerate(sessions)]
    second = managed.ask(sessions[0], "Second request")
    await managed.manager.pump()
    active = {item["id"] for item in managed.driver.deliveries}
    assert len(active) == 3
    waiting = managed.delivery(second)
    assert waiting["state"] == "held"
    assert waiting["held_reason"] == "outstanding"
    fourth = managed.delivery(messages[3])
    assert (fourth["state"], fourth["held_reason"]) == ("held", "slot")
    await finish(managed, managed.delivery(messages[0])["id"])
    await managed.manager.pump()
    assert managed.delivery(messages[0])["state"] == "answered"
    assert len(managed.driver.deliveries) == 4
    assert managed.driver.deliveries[-1]["id"] == fourth["id"]
    assert len({item["id"] for item in managed.driver.deliveries}) == 4


@asynchronous
async def test_quiet_time_excludes_unfinished_external_tool(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(
        delivery,
        "activity",
        id="call",
        origin="external",
        tool_kind="read",
        title="Inspect file",
        status="started",
    )
    managed.clock.advance(minutes=18)
    await managed.manager.pulse()
    assert delivery not in managed.driver.interrupts
    await managed.driver.emit(
        delivery, "activity", id="call", origin="external", status="completed"
    )
    managed.clock.advance(minutes=14)
    await managed.manager.pulse()
    assert delivery not in managed.driver.interrupts
    managed.clock.advance(minutes=1)
    await managed.manager.pulse()
    assert delivery in managed.driver.interrupts
    managed.clock.advance(seconds=11)
    await managed.manager.pulse()
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "timeout")


@asynchronous
async def test_open_tool_cannot_extend_hard_deadline(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(
        delivery,
        "activity",
        id="long",
        tool_kind="read",
        title="Inspect",
        status="started",
        origin="external",
    )
    managed.clock.advance(minutes=59)
    await managed.manager.pulse()
    assert delivery not in managed.driver.interrupts
    managed.clock.advance(minutes=1)
    await managed.manager.pulse()
    managed.clock.advance(seconds=11)
    await managed.manager.pulse()
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "timeout")


@asynchronous
async def test_permission_expiry_denies_once_and_suspends_silence(managed):
    session = await managed.open()
    _, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await card(managed, delivery, "review")
    managed.clock.advance(minutes=29)
    await managed.manager.pulse()
    assert delivery not in managed.driver.interrupts
    settled = managed.driver.turns[delivery].permission_settlements
    assert "review" not in settled
    managed.clock.advance(minutes=1)
    await managed.manager.pulse()
    await asyncio.sleep(0)
    assert settled["review"]["decision"] == "deny"
    await managed.manager.pulse()
    assert list(settled) == ["review"]
    row = managed.store.row("SELECT state FROM permission_requests WHERE delivery = ?", delivery)
    assert row["state"] == "expired"


@asynchronous
async def test_stop_invalidates_card_and_reaps_unresponsive_driver(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await card(managed, delivery, "open")
    managed.driver.ignore_stop = True
    await managed.manager.stop(session["id"])
    await asyncio.sleep(0)
    assert managed.driver.turns[delivery].permission_settlements == {"open": None}
    managed.clock.advance(seconds=11)
    await managed.manager.pulse()
    await managed.manager.pulse()
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("cancelled", "interrupted")
    assert managed.host.reaps.count(session["id"]) == 1
    assert (
        managed.store.row(
            "SELECT COUNT(*) AS n FROM delivery_facts WHERE delivery = ? AND fact = 'cancelled' AND ordinal = 0",
            delivery,
        )["n"]
        == 1
    )


@asynchronous
async def test_only_closing_text_becomes_the_reply(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="I will check.")
    await managed.driver.emit(
        delivery,
        "activity",
        id="work",
        origin="external",
        tool_kind="read",
        title="Inspect",
        status="completed",
    )
    await managed.driver.emit(delivery, "text", block="Found ")
    await managed.driver.emit(
        delivery,
        "activity",
        id="guide",
        origin="service",
        tool_kind="other",
        title="Guide",
        status="completed",
    )
    await managed.driver.emit(delivery, "text", block="two points.")
    await managed.driver.emit(delivery, "ended", outcome="completed")
    row = managed.delivery(message)
    assert row["state"] == "answered"
    reply = managed.store.row("SELECT payload FROM messages WHERE id = ?", row["outcome_message"])
    assert json.loads(reply["payload"])["body"]["text"] == "Found two points."


@asynchronous
async def test_native_success_without_post_tool_text_is_retryable(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="I will look.")
    await managed.driver.emit(
        delivery,
        "activity",
        id="work",
        origin="external",
        tool_kind="read",
        title="Inspect",
        status="completed",
    )
    await managed.driver.emit(delivery, "ended", outcome="completed")
    row = managed.delivery(message)
    assert (row["state"], row["failure"], row["outcome_message"]) == ("failed", "no-reply", None)
    assert len(managed.driver.deliveries) == 1


def _ended(case, delivery):
    row = case.store.row(
        "SELECT payload FROM turn_events WHERE delivery = ? AND kind = 'ended'", delivery
    )
    return json.loads(row["payload"])


@asynchronous
async def test_reported_failure_after_text_still_answers_and_says_why(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="Here are the four folders.")
    await managed.driver.emit(delivery, "ended", outcome="failed", reason="context-limit")
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("answered", None)
    reply = managed.store.row("SELECT payload FROM messages WHERE id = ?", row["outcome_message"])
    assert json.loads(reply["payload"])["body"]["text"] == (
        "Here are the four folders.\n\n[This reply may be incomplete. "
        "The conversation reached the agent's context limit.]"
    )
    assert _ended(managed, delivery) == {
        "outcome": "failed",
        "reason": "context-limit",
        "detail": "The conversation reached the agent's context limit.",
    }


@asynchronous
async def test_failure_without_text_or_imposed_by_the_manager_does_not_answer(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "ended", outcome="failed", reason="agent-exited")
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "agent-exited")
    assert _ended(managed, delivery)["detail"] == "The agent program stopped before it finished."

    message, delivery = await dispatch(managed, session, "Second request")
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="Partial")
    managed.clock.advance(minutes=61)
    await managed.driver.emit(delivery, "ended", outcome="failed", reason="agent-exited")
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "timeout")
    assert _ended(managed, delivery)["detail"] == "The agent did not finish in time."


@asynchronous
async def test_reported_failure_with_an_oversized_reply_stays_failed(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="x" * 32768)
    await managed.driver.emit(delivery, "ended", outcome="failed", reason="budget")
    row = managed.delivery(message)
    assert (row["state"], row["failure"]) == ("failed", "budget")


def test_every_reason_code_has_plain_wording():
    from typing import get_args

    from macpd.sessions.adapter import REASON_WORDING, ReasonCode

    assert set(REASON_WORDING) == set(get_args(ReasonCode))
    assert all(text.endswith(".") and len(text) <= 512 for text in REASON_WORDING.values())


@asynchronous
async def test_shutdown_preserves_only_work_that_never_reached_driver(managed):
    session = await managed.open()
    first, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    second = managed.ask(session, "Queue this request")
    await managed.manager.pump()
    await managed.manager.shutdown()
    managed.clock.advance(seconds=11)
    await managed.manager.pulse()
    ended = managed.delivery(first)
    assert (ended["state"], ended["failure"]) == ("failed", "app-quit")
    waiting = managed.delivery(second)
    assert waiting["state"] in {"pending", "held", "queued"}
    assert waiting["id"] not in {item["id"] for item in managed.driver.deliveries}


@asynchronous
async def test_hold_expires_at_24_hours_without_native_handoff(managed):
    session = await managed.open()
    first, _ = await dispatch(managed, session)
    second = managed.ask(session, "This request must expire in the queue.")
    await managed.manager.pump()
    assert managed.delivery(second)["state"] == "held"
    managed.clock.advance(hours=24)
    await managed.manager.pulse()
    await managed.manager.pump()
    waiting = managed.delivery(second)
    assert waiting["state"] == "expired"
    assert waiting["id"] not in {item["id"] for item in managed.driver.deliveries}
    assert managed.delivery(first)["id"] != waiting["id"]


@asynchronous
async def test_journaled_end_recovers_once_after_projection_failure(managed):
    session = await managed.open()
    message, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await managed.driver.emit(delivery, "text", block="A durable reply")

    def crash(phase):
        if phase == "ledger_before_commit":
            raise RuntimeError("injected projection interruption")

    managed.store.fault = crash
    with pytest.raises(RuntimeError, match="injected projection interruption"):
        await managed.driver.emit(delivery, "ended", outcome="completed")
    assert (
        managed.store.row(
            "SELECT COUNT(*) AS n FROM messages WHERE parent = ?", message["messageId"]
        )["n"]
        == 0
    )
    await managed.restart()
    await managed.manager.recover()
    row = managed.delivery(message)
    assert row["state"] == "answered"
    assert (
        managed.store.row(
            "SELECT COUNT(*) AS n FROM messages WHERE parent = ?", message["messageId"]
        )["n"]
        == 1
    )
    assert (
        managed.store.row(
            "SELECT COUNT(*) AS n FROM agent_operation_receipts WHERE delivery = ? AND operation = 'answer'",
            delivery,
        )["n"]
        == 1
    )
    assert managed.driver.deliveries == []


@pytest.mark.parametrize("owner_first", [True, False])
@asynchronous
async def test_native_withdrawal_races_remember_for_one_card(managed, owner_first):
    session = await managed.open()
    _, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await card(managed, delivery, "target")
    await card(managed, delivery, "other")
    target = managed.store.row(
        "SELECT id FROM permission_requests WHERE delivery=? AND tool_call='tool-target'", delivery
    )["id"]
    if owner_first:
        await managed.manager.decide(managed.owner, target, "allow", remember=True)
    await managed.driver.emit(delivery, "permission-withdrawn", tool_call_id="tool-target")
    if not owner_first:
        with pytest.raises(WireError) as refused:
            await managed.manager.decide(managed.owner, target, "allow", remember=True)
        assert refused.value.code == "ledger_conflict"
    await asyncio.sleep(0)
    assert managed.store.row("SELECT COUNT(*) AS n FROM permission_rules")["n"] == int(owner_first)
    states = {
        row["tool_call"]: row["state"]
        for row in managed.store.rows(
            "SELECT tool_call, state FROM permission_requests WHERE delivery=?", delivery
        )
    }
    assert states == {
        "tool-target": "allowed" if owner_first else "cancelled",
        "tool-other": "pending",
    }
    assert managed.driver.turns[delivery].permission_settlements == {
        "target": {"decision": "allow", "remember": True} if owner_first else None
    }
    assert managed.session(session)["state"] == "waiting-permission"


@asynchronous
async def test_remembered_command_settles_without_second_pending_card(managed):
    session = await managed.open()
    _, delivery = await dispatch(managed, session)
    await managed.driver.emit(delivery, "accepted")
    await card(managed, delivery, "first")
    request = managed.store.row("SELECT id FROM permission_requests WHERE delivery = ?", delivery)
    await managed.manager.decide(managed.owner, request["id"], "allow", remember=True)
    await asyncio.sleep(0)
    assert managed.driver.turns[delivery].permission_settlements["first"]["decision"] == "allow"
    await card(managed, delivery, "second")
    await asyncio.sleep(0)
    assert managed.driver.turns[delivery].permission_settlements["second"]["decision"] == "allow"
    assert (
        managed.store.row(
            "SELECT COUNT(*) AS n FROM permission_requests WHERE delivery = ? AND state = 'pending'",
            delivery,
        )["n"]
        == 0
    )


@asynchronous
async def test_personal_profile_is_refused_before_any_native_open(managed):
    from macpd.sessions.adapter import AdapterError

    session = await managed.open()
    before = len(managed.driver.opened)
    with pytest.raises(AdapterError) as error:
        await managed.manager.create(
            managed.owner,
            endpoint=session["endpoint"],
            conversation=session["conversation"],
            name="personal",
            folder=managed.folder,
            connector="macp.claude-code",
            profile="personal",
        )
    assert error.value.code == "unsupported"
    assert len(managed.driver.opened) == before


@asynchronous
async def test_handoff_before_queue_expiry_preserves_the_turn_deadline(managed):
    session = await managed.open()
    message = managed.ask(session, "Please finish this late-admitted request")
    managed.manager.intake.ingest()
    managed.manager.intake.schedule()
    queued = managed.delivery(message)
    assert queued["state"] == "queued"
    original_expiry = queued["expires"]
    from macpd.ledger import timestamp

    managed.clock.value = timestamp(original_expiry) - timedelta(minutes=1)
    await managed.manager.pump()
    await managed.driver.emit(queued["id"], "accepted")
    await managed.driver.emit(queued["id"], "text", block="Finished on time.")
    managed.clock.advance(minutes=2)
    await managed.manager.pulse()
    await managed.driver.emit(queued["id"], "ended", outcome="completed")
    row = managed.delivery(message)
    assert row["state"] == "answered"
    assert row["expires"] == original_expiry
    assert managed.replies(message)


_TRUST_ALL = {
    "id": "trust-all",
    "label": "Trust all tools",
    "description": "MACP approves every tool call.",
    "approves": ["command", "edit", "other"],
    "changeable": True,
    "runsCommandsWithoutAsking": True,
}


async def _level_card(case, level, *, tool, action, detail, tool_input=None):
    from macpd import registry

    case.manager._levels = lambda _provider: (*registry.FALLBACK_LEVELS, _TRUST_ALL)
    session = await case.open(f"agent-{case.counter}-{level}", permissions=level)
    _, delivery = await dispatch(case, session)
    await case.driver.emit(delivery, "accepted")
    await case.driver.permission(
        delivery,
        "call",
        tool_call_id="tool-call",
        tool=tool,
        summary="Use a tool",
        action=action,
        detail=detail,
        expires_at=case.clock.now() + timedelta(hours=2),
        **({} if tool_input is None else {"tool_input": tool_input}),
    )
    await asyncio.sleep(0)
    row = case.store.row(
        "SELECT state, rule, decided_by FROM permission_requests WHERE delivery = ?", delivery
    )
    settled = case.driver.turns[delivery].permission_settlements.get("call")
    return row, settled, case.session(session)["state"]


@asynchronous
async def test_a_level_that_approves_every_kind_allows_any_call_without_a_card(managed):
    row, settled, state = await _level_card(
        managed, "trust-all", tool="unknown_tool", action="other", detail={}
    )
    assert (row["state"], row["rule"], row["decided_by"]) == ("allowed", None, None)
    assert settled == {"decision": "allow"}
    assert state == "working"


@asynchronous
async def test_the_ask_level_keeps_the_card_pending(managed):
    row, settled, state = await _level_card(
        managed, "ask", tool="unknown_tool", action="other", detail={}
    )
    assert row["state"] == "pending" and settled is None
    assert state == "waiting-permission"


@asynchronous
async def test_the_fallback_allow_edits_level_allows_only_classified_edits(managed):
    target = str(managed.folder / "notes.txt")
    row, settled, _ = await _level_card(
        managed,
        "allow-edits",
        tool="Write",
        action="edit",
        detail={"path": target},
        tool_input={"file_path": target, "content": "notes"},
    )
    assert (row["state"], row["rule"]) == ("allowed", None)
    assert settled == {"decision": "allow"}
    protected = str(managed.folder / ".git" / "config")
    row, settled, _ = await _level_card(
        managed,
        "allow-edits",
        tool="Write",
        action="edit",
        detail={"path": protected},
        tool_input={"file_path": protected, "content": "notes"},
    )
    assert row["state"] == "pending" and settled is None
    row, settled, _ = await _level_card(
        managed,
        "allow-edits",
        tool="Bash",
        action="command",
        detail={"command": "echo sample", "cwd": str(managed.folder)},
    )
    assert row["state"] == "pending" and settled is None


@asynchronous
async def test_an_undeclared_level_approves_nothing(managed):
    row, settled, _ = await _level_card(
        managed, "bypass", tool="unknown_tool", action="other", detail={}
    )
    assert row["state"] == "pending" and settled is None


def _fallback_levels(case):
    from macpd import registry

    case.manager._levels = lambda _provider: registry.FALLBACK_LEVELS


def _change_level(case, session, level, authorize=None):
    from macpd.api import session_routes

    return session_routes._set_level(
        case.manager,
        case.owner,
        session["id"],
        level,
        authorize or (lambda: case.owner),
        between_turns=False,
    )


@asynchronous
async def test_a_level_change_holds_new_handoffs_until_the_connector_applied_it(managed):
    _fallback_levels(managed)
    session = await managed.open()
    driver = managed.driver
    release = asyncio.Event()
    asked = []
    apply_level, deliver = driver.set_permissions, driver.deliver

    async def slow(value, permissions):
        asked.append(permissions)
        await release.wait()
        await apply_level(value, permissions)

    seen = []

    async def record(value, delivery, sink):
        seen.append(value["spec"]["permissions"])
        await deliver(value, delivery, sink)

    driver.set_permissions, driver.deliver = slow, record
    change = asyncio.create_task(_change_level(managed, session, "allow-edits"))
    while not asked:
        await asyncio.sleep(0)
    _, delivery = await dispatch(managed, session)
    assert seen == [] and managed.ledger.handoff_at(delivery) is None
    release.set()
    assert await change is True
    await managed.manager.pump()
    assert seen == ["allow-edits"]
    assert driver.levels == [(session["id"], "allow-edits")]
    assert managed.session(session)["permissions"] == "allow-edits"


@asynchronous
async def test_a_level_change_waits_for_a_handoff_in_flight(managed):
    _fallback_levels(managed)
    session = await managed.open()
    driver = managed.driver
    entered, release = asyncio.Event(), asyncio.Event()
    deliver = driver.deliver

    async def slow(value, delivery, sink):
        entered.set()
        await release.wait()
        await deliver(value, delivery, sink)

    driver.deliver = slow
    managed.ask(session)
    pump = asyncio.create_task(managed.manager.pump())
    await entered.wait()
    change = asyncio.create_task(_change_level(managed, session, "allow-edits"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert driver.levels == [] and not change.done()
    release.set()
    await pump
    assert await change is True
    assert driver.levels == [(session["id"], "allow-edits")]


@asynchronous
async def test_a_level_change_refused_after_the_native_call_restores_the_native_level(managed):
    from macpd.api import session_routes

    _fallback_levels(managed)
    session = await managed.open()
    driver = managed.driver
    revoked = []
    apply_level = driver.set_permissions

    async def revoke(value, permissions):
        await apply_level(value, permissions)
        revoked.append(True)

    def authorize():
        if revoked:
            raise WireError(401, "unauthorized", "Revoked")
        return managed.owner

    driver.set_permissions = revoke
    with pytest.raises(WireError) as raised:
        await session_routes.patch(
            managed.manager,
            authorize,
            session["id"],
            {"name": "Renamed", "permissions": "allow-edits"},
        )
    assert raised.value.status == 401
    # Neither the name nor the level landed, and the agent is back at the recorded level.
    row = managed.session(session)
    assert (row["name"], row["permissions"]) == ("agent", "ask")
    assert driver.levels == [(session["id"], "allow-edits"), (session["id"], "ask")]
    assert session["id"] not in managed.manager._level_changing


@asynchronous
async def test_a_level_change_with_an_unknown_native_outcome_restores_the_native_level(managed):
    _fallback_levels(managed)
    session = await managed.open()
    driver = managed.driver
    apply_level = driver.set_permissions

    async def time_out_once(value, permissions):
        await apply_level(value, permissions)
        if len(driver.levels) == 1:
            raise asyncio.TimeoutError

    driver.set_permissions = time_out_once
    with pytest.raises(WireError) as raised:
        await _change_level(managed, session, "allow-edits")
    assert raised.value.code == "ledger_conflict"
    assert managed.session(session)["permissions"] == "ask"
    assert driver.levels == [(session["id"], "allow-edits"), (session["id"], "ask")]


def test_a_provider_s_levels_are_read_once(managed):
    from macpd import registry

    reads = []

    def lookup(provider_id):
        reads.append(provider_id)
        return registry.FALLBACK_LEVELS if provider_id == "listed" else ()

    managed.manager._lookup = lookup
    for _ in range(2):
        assert managed.manager._levels("listed") == registry.FALLBACK_LEVELS
        assert managed.manager._levels("missing") == ()
    assert reads == ["listed", "missing", "missing"]


@asynchronous
async def test_a_session_start_takes_its_level_from_the_manager_s_levels(managed):
    from macpd import registry
    from macpd.api import session_routes

    # The pack on disk declares bypass; the levels the manager read do not.
    managed.manager._lookup = lambda _provider: registry.FALLBACK_LEVELS
    request = {
        "connector": "macp.claude-code",
        "adapter": "start",
        "name": "agent",
        "folder": str(managed.folder),
        "profile": "neutral",
        "permissions": "bypass",
        "idempotencyKey": "start",
        "dryRun": True,
    }
    with pytest.raises(WireError) as raised:
        await session_routes.start(managed.manager, lambda: managed.owner, request)
    assert raised.value.status == 400
    status, result = await session_routes.start(
        managed.manager, lambda: managed.owner, dict(request, permissions="allow-edits")
    )
    assert status == 200
    assert result["warnings"][0]["code"] == "permission-preset"
