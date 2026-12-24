"""Shared §6.3 scenarios against the scripted peer and durable service records."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from macpd.agentops import OperationError
from macpd.agentops.credentials import TOKEN_ENV
from macpd.ledger import timestamp, views
from macpd.sessions.proofs import Proofs

_CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "v3" / "schemas"


async def _request(case, *, name="agent", text="Review alpha and beta."):
    session = await case.open(name)
    message = case.ask(session, text)
    await case.manager.pump()
    return session, message, case.delivery(message)["id"]


def _reply(case, message):
    (reply,) = case.replies(message)
    assert reply["parent"] == message["messageId"]
    return json.loads(reply["payload"])


async def _error(code, call, *args, **kwargs):
    with pytest.raises(OperationError) as caught:
        await call(*args, **kwargs)
    assert caught.value.code == code


def _guide(quote="alpha"):
    return {
        "kind": "drill",
        "plan": {
            "kind": "start",
            "mode": "drill",
            "planId": "review",
            "revision": 1,
            "fallback": "Review the excerpt.",
            "source": {"request": True},
            "steps": [
                {"stepId": "excerpt", "text": "Review the first word.", "quote": quote},
                {"stepId": "last", "text": "Review the second word.", "quote": "beta"},
            ],
        },
    }


async def S1_check_no_binary_or_login(case):
    for reason in ("not-installed", "sign-in-needed"):
        case.peer.block(reason)
        session = await case.open(reason)
        assert (session["state"], session["reason"], session["native_id"]) == (
            "blocked",
            reason,
            None,
        )
    assert not case.store.rows("SELECT * FROM deliveries")
    assert not case.store.rows("SELECT * FROM turn_events")


async def S2_open_without_turn(case):
    session = await case.open()
    assert session["state"] == "ready"
    assert session["native_id"]
    assert session["usage"] is None
    assert not case.store.rows("SELECT * FROM deliveries")
    assert not case.store.rows("SELECT * FROM turn_events")


async def S3_reply_facts_and_usage(case):
    _, message, delivery = await _request(case)
    assert case.facts(delivery) == ["queued"]
    await case.peer.accept(delivery)
    accepted_facts = ["queued", "delivered"] if case.peer.accepts_before_read else ["queued"]
    assert case.facts(delivery) == accepted_facts
    await case.peer.text(delivery, "Review complete.")
    assert case.facts(delivery) == ["queued", "delivered", "read"]
    await case.peer.report_usage(delivery)
    await case.peer.finish(delivery)
    assert case.facts(delivery) == ["queued", "delivered", "read", "answered"]
    row = case.delivery(message)
    reply = _reply(case, message)
    assert reply["body"]["text"] == "Review complete."
    assert reply["messageId"] == row["outcome_message"]
    assert row["usage_source"] == case.peer.usage_source
    assert json.loads(row["usage"])["inputTokens"] == 4


async def S4_keep_native_context(case):
    token = "orchid-94"
    session, _, delivery = await _request(case, text=f"Remember the token {token}.")
    await case.peer.remember(delivery, token)
    message = case.ask(session, "Repeat the token from the previous turn.")
    await case.manager.pump()
    await case.peer.recall(case.delivery(message)["id"])
    assert _reply(case, message)["body"]["text"] == token


async def S5_decline(case):
    if case.peer.kind == "managed":
        pytest.skip("Managed delivery transitions do not support reader decline")
    _, message, delivery = await _request(case)
    await case.peer.decline(delivery, "Unable to review")
    assert case.delivery(message)["state"] == "declined"
    assert case.facts(delivery)[-1] == "declined"
    fact = case.store.row(
        "SELECT detail FROM delivery_facts WHERE delivery = ? AND fact = 'declined'", delivery
    )
    assert "Unable to review" in fact["detail"]
    assert not case.replies(message)


async def S6_progress(case):
    if case.peer.kind == "managed":
        pytest.skip("Managed agent operations have no request progress operation")
    _, message, delivery = await _request(case)
    await case.peer.progress(delivery, "Reviewing the excerpt")
    assert "progress" in case.facts(delivery)
    assert case.delivery(message)["state"] in {"delivered", "read"}
    assert not case.replies(message)


async def S7_valid_plan_and_invalid_fallback(case):
    session, message, delivery = await _request(case)
    await case.peer.accept(delivery)
    await case.peer.text(delivery, "Here is the guided review.")
    await case.op(session, delivery, "start_guide", _guide(), via="mcp")
    await case.peer.finish(delivery)
    reply = _reply(case, message)
    assert reply["body"]["guided"]["answersMessageId"] == message["messageId"]
    assert reply["body"]["text"] == "Here is the guided review."

    fallback_request = case.ask(session)
    await case.manager.pump()
    delivery = case.delivery(fallback_request)["id"]
    await case.peer.accept(delivery)
    await case.peer.text(delivery, "Here is the plain review.")
    await _error(
        "invalid_plan",
        case.op,
        session,
        delivery,
        "start_guide",
        _guide("missing literal quote"),
        via="mcp",
    )
    await case.peer.finish(delivery)
    body = _reply(case, fallback_request)["body"]
    assert body["text"] == "Here is the plain review."
    assert "guided" not in body


async def S8_answer_idempotency(case):
    session, message, delivery = await _request(case)
    await case.peer.reply(delivery, "My first answer.")
    first = await case.op(session, delivery, "answer", {"text": "My first answer."}, key="repeat")
    again = await case.op(session, delivery, "answer", {"text": "My first answer."}, key="another")
    assert first == again == {"message_id": case.delivery(message)["outcome_message"]}
    await _error(
        "already_answered",
        case.op,
        session,
        delivery,
        "answer",
        {"text": "A different answer."},
    )
    _reply(case, message)


async def S9_answer_after_cancel(case):
    session, message, delivery = await _request(case)
    await case.peer.accept(delivery)
    await case.peer.text(delivery, "Still working.")
    case.cancel_request(message)
    await _error(
        "request_closed",
        case.op,
        session,
        delivery,
        "answer",
        {"text": "A late answer."},
    )
    assert not case.replies(message)


async def S10_fifo_and_release(case):
    session, first_message, first = await _request(case)
    case.clock.advance(seconds=1)
    second_message = case.ask(session, "A second request.")
    await case.manager.pump()
    second = case.delivery(second_message)
    assert (second["state"], second["held_reason"]) == ("held", "outstanding")
    await case.peer.accept(first)
    await case.peer.text(first, "Still working.")
    await case.manager.pump()
    assert case.delivery(second_message)["state"] == "held"
    await case.peer.finish(first)
    await case.manager.pump()
    assert case.delivery(first_message)["state"] == "answered"
    assert case.delivery(second_message)["state"] == "queued"
    await case.peer.reply(second["id"], "Second response.")
    assert case.delivery(second_message)["state"] == "answered"


async def S11_unaccepted_expires(case):
    session = await case.open()
    message = case.ask(session)
    # Reserve the durable queue slot without starting the native handoff.
    case.manager.intake.ingest()
    case.manager.intake.schedule()
    delivery = case.delivery(message)
    case.clock.value = timestamp(delivery["expires"]) - timedelta(milliseconds=1)
    case.manager.intake.schedule()
    assert case.delivery(message)["state"] == "queued"
    case.clock.advance(milliseconds=1)
    await case.manager.pulse()
    assert case.delivery(message)["state"] == "expired"
    assert case.facts(delivery["id"]) == ["queued", "expired"]
    assert not case.replies(message)


async def S12_foreign_delivery_id(case):
    _, message, delivery = await _request(case)
    other = await case.open("other")
    await case.peer.accept(delivery)
    await case.peer.text(delivery, "Finishing shortly.")
    await _error(
        "unknown_request",
        case.op,
        other,
        delivery,
        "answer",
        {"text": "An unrelated answer."},
    )
    assert not case.replies(message)
    assert case.delivery(message)["state"] == "read"


async def S13_restart_mid_delivery(case):
    session, message, delivery = await _request(case)
    await case.peer.accept(delivery)
    await case.peer.text(delivery, "A partial response.")
    await case.restart()
    row = case.delivery(message)
    assert (row["id"], row["state"], row["failure"]) == (delivery, "failed", "service-restart")
    assert case.peer.recovered(session)
    assert not case.replies(message)
    await case.manager.pump()
    assert case.delivery(message)["id"] == delivery
    assert case.delivery(message)["state"] == "failed"
    assert not case.replies(message)


async def S14_session_states(case):
    session = await case.open()
    assert session["state"] == "ready"
    message = case.ask(session)
    await case.manager.pump()
    delivery = case.delivery(message)["id"]
    await case.peer.accept(delivery)
    accepted_state = "working" if case.peer.accepts_before_read else "ready"
    assert case.session(session)["state"] == accepted_state
    await case.peer.text(delivery, "Finished.")
    assert case.session(session)["state"] == "working"
    await case.peer.finish(delivery)
    assert case.session(session)["state"] == "ready"
    case.peer.block("sign-in-needed")
    blocked = await case.open("signed-out")
    assert (blocked["state"], blocked["reason"]) == ("blocked", "sign-in-needed")


async def S15_interrupt_and_next_request(case):
    if not case.peer.declares.get("turn.stop"):
        pytest.skip("Adapter does not declare turn.stop")
    session, message, delivery = await _request(case)
    await case.peer.accept(delivery)
    if not case.peer.accepts_before_read:
        await case.peer.text(delivery, "Still working.")
    await case.manager.stop(session["id"])
    # Cancel forwarding does not settle the native turn.
    expected_state = "delivered" if case.peer.accepts_before_read else "read"
    assert case.delivery(message)["state"] == expected_state
    await case.peer.settle_interrupt(delivery)
    row = case.delivery(message)
    assert (row["state"], row["failure"]) == ("cancelled", "interrupted")
    assert not case.replies(message)
    again = case.ask(session, "A second request after Stop.")
    await case.manager.pump()
    await case.peer.reply(case.delivery(again)["id"], "The next request works.")
    assert _reply(case, again)["body"]["text"] == "The next request works."


async def S16_permission_allow_and_deny(case):
    if not case.peer.declares.get("permissions.routed"):
        pytest.skip("Adapter does not declare permissions.routed")
    session = await case.open()
    for decision in ("allow", "deny"):
        message = case.ask(session, f"Request action with owner decision {decision}.")
        await case.manager.pump()
        delivery = case.delivery(message)["id"]
        await case.peer.accept(delivery)
        await case.peer.request_permission(delivery, case.folder)
        card = case.store.row("SELECT * FROM permission_requests WHERE delivery = ?", delivery)
        assert card["state"] == "pending"
        assert case.session(session)["state"] == "waiting-permission"
        await case.manager.decide(case.owner, card["id"], decision)
        await case.peer.continue_after_permission(delivery)
        owner_decision = case.store.row(
            "SELECT state FROM permission_requests WHERE id = ?", card["id"]
        )
        assert owner_decision["state"] == {"allow": "allowed", "deny": "denied"}[decision]
        assert _reply(case, message)["body"]["text"] == "The action succeeded."
        events = case.store.rows(
            """SELECT payload FROM turn_events WHERE delivery = ? AND kind = 'activity'
               ORDER BY seq""",
            delivery,
        )
        started, settled = (json.loads(event["payload"]) for event in events)
        expected = case.peer.permission_activity_status[decision]
        assert started["status"] == "started"
        assert settled["status"] == expected
        assert settled["id"] == started["id"]
        assert settled["title"] == started["title"]
        if case.peer.permission_activity_has_detail:
            result = {"result": expected} if case.peer.permission_activity_detail_result else {}
            assert settled["detail"] == {**started["detail"], **result}
        else:
            assert "detail" not in started and "detail" not in settled
        assert case.session(session)["state"] == "ready"


async def S17_no_secrets(case):
    session = await case.open()
    descriptor = case.host.agent_ops_server(session["id"])
    token = descriptor["env"][TOKEN_ENV]
    if case.host.credentials.resolve(token) != session["id"]:
        pytest.fail("The private MCP descriptor cannot be authenticated", pytrace=False)
    credential = case.workspace.human.token
    case.host.log("Test redaction", fields={"credential": token})
    message = case.ask(session)
    await case.manager.pump()
    delivery = case.delivery(message)["id"]
    await case.peer.reply(delivery, "The requested review is complete.")
    result = _reply(case, message)
    events = [tuple(row) for row in case.store.rows("SELECT * FROM turn_events")]
    surfaces = repr(
        (
            descriptor["args"],
            case.host.launches,
            case.host.logs,
            events,
            result,
            views.activity(case.store, case.owner, delivery, 0),
        )
    )
    if any(secret in surfaces for secret in (token, credential)):
        pytest.fail("A credential reached an observable surface", pytrace=False)
    if "[REDACTED]" not in surfaces:
        pytest.fail("The credential log entry was not redacted", pytrace=False)


# Each declared value has a scenario with a corresponding behavioral assertion.
_CAPABILITY_SCENARIOS = {
    "deliver.wake": S10_fifo_and_release,
    "turn.stop": S15_interrupt_and_next_request,
    "turn.events": (S3_reply_facts_and_usage, S16_permission_allow_and_deny),
    "permissions.routed": S16_permission_allow_and_deny,
    "guide.plan": S7_valid_plan_and_invalid_fallback,
    "presence": S14_session_states,
    "evidence": S3_reply_facts_and_usage,
}


async def S18_capability_honesty(case):
    manifest = json.loads((_CONTRACTS / "capabilities.json").read_text())
    known = set(manifest["$defs"]["capabilityValues"]["properties"])
    declared = case.peer.declares
    assert declared.keys() <= known
    assert declared.keys() <= _CAPABILITY_SCENARIOS.keys()
    report = {key: "covered" if key in declared else "skipped" for key in known}
    for key, status in report.items():
        if status == "covered":
            checks = _CAPABILITY_SCENARIOS[key]
            assert all(
                check in SCENARIOS for check in (checks if isinstance(checks, tuple) else (checks,))
            )
    session = await case.open()
    proofs = Proofs(case.ledger)
    initially = proofs.resolve(session["id"])
    assert initially["values"] == declared
    assert set(initially["assumed"]) == declared.keys()
    for key in known - declared.keys():
        assert report[key] == "skipped"
        assert not proofs.record(session["id"], key, result="proven", source="first-use")
    assert not case.store.rows("SELECT * FROM capability_proofs")


SCENARIOS = (
    S1_check_no_binary_or_login,
    S2_open_without_turn,
    S3_reply_facts_and_usage,
    S4_keep_native_context,
    S5_decline,
    S6_progress,
    S7_valid_plan_and_invalid_fallback,
    S8_answer_idempotency,
    S9_answer_after_cancel,
    S10_fifo_and_release,
    S11_unaccepted_expires,
    S12_foreign_delivery_id,
    S13_restart_mid_delivery,
    S14_session_states,
    S15_interrupt_and_next_request,
    S16_permission_allow_and_deny,
    S17_no_secrets,
    S18_capability_honesty,
)
