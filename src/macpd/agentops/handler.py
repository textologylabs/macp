"""Commit authenticated operations with their delivery-scoped receipts."""

from __future__ import annotations

import json
import sqlite3
from typing import cast

from macpd.agentops import (
    AgentOperation,
    AnswerInput,
    Binding,
    OperationError,
    OperationResult,
    StartGuideInput,
)
from macpd.agentops.ops import answer_text, binding_for, checked_guide, operation_digest
from macpd.guides import NativeReply
from macpd.ledger import Ledger, terminal_deliveries, timestamp
from macpd.store.kernel import Object, Principal, Store
from macpd.store.wire import MAX_BODY, WireError, encode, utc_now


class Handler:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def apply(
        self,
        session: str,
        delivery: str,
        op: AgentOperation,
        input: AnswerInput | StartGuideInput,
        key: str,
        via: Binding,
    ) -> OperationResult:
        return apply_to_store(self.store, session, delivery, op, input, key, via)


def _turn_ended(store: Store, delivery: str) -> bool:
    return (
        store.row("SELECT 1 FROM turn_events WHERE delivery = ? AND kind = 'ended'", delivery)
        is not None
    )


def active_delivery(store: Store, session_id: str) -> str | None:
    """Capture the current managed turn for an authenticated binding."""

    with store.condition:
        row = store.row(
            """SELECT d.id, d.expires FROM sessions AS s JOIN deliveries AS d
               ON d.session = s.id AND d.id = s.active_delivery
               WHERE s.id = ? AND s.kind = 'managed' AND d.state IN ('delivered', 'read')""",
            session_id,
        )
        if row is None or timestamp(row["expires"]) <= timestamp(utc_now()):
            return None
        delivery = str(row["id"])
        return None if _turn_ended(store, delivery) else delivery


def _request(
    store: Store,
    delivery: str,
    principal: Principal,
) -> tuple[sqlite3.Row, Object, str]:
    items = store.rows(
        """SELECT i.*, r.resolved, o.state AS obligation
           FROM delivery_items AS i
           JOIN request_details AS r ON r.id = i.request AND r.message = i.message
           JOIN obligations AS o ON o.message = i.message AND o.recipient = r.recipient
           WHERE i.delivery = ? AND r.recipient = ?""",
        delivery,
        principal.endpoint_id,
    )
    if len(items) != 1:
        raise OperationError("unknown_request")
    item = items[0]
    message = store.message_row(principal, item["message"])
    member = store.access(principal, message["conversation"])
    request = json.loads(message["payload"])
    if member["epoch"] != item["recipient_epoch"]:
        raise OperationError("not_member")
    if (
        request["revision"] != item["message_revision"]
        or item["resolved"] is not None
        or item["obligation"] != "pending"
    ):
        raise OperationError("request_closed")
    return item, request, str(message["topic"])


def _pin_sources(store: Store, topic: str, guide: NativeReply) -> None:
    for source in guide.sources:
        store.run(
            """INSERT INTO external_sources(topic, id, revision, text) VALUES (?, ?, ?, ?)
               ON CONFLICT(topic, id, revision) DO NOTHING""",
            topic,
            source.source_id,
            source.revision,
            source.text,
        )


def _answer(
    store: Store,
    principal: Principal,
    delivery: str,
    payload: Object,
    digest: str,
    item: sqlite3.Row,
    request: Object,
    topic: str,
) -> OperationResult:
    text = answer_text(payload)
    body: Object = {"text": text}
    staged = store.row(
        "SELECT guide FROM agent_operation_receipts WHERE delivery = ? AND operation = 'start_guide'",
        delivery,
    )
    if staged is not None:
        if "guide" in payload:
            raise OperationError("invalid_plan")
        body["guided"] = json.loads(staged["guide"])["guided"]
    elif "guide" in payload:
        guide = checked_guide(payload["guide"], request=request, endpoint=principal.endpoint_id)
        _pin_sources(store, topic, guide)
        body["guided"] = guide.body["guided"]
    post = {
        "idempotencyKey": f"agent-answer:{delivery}:{digest}",
        "destination": request["destination"],
        "intent": "send",
        "mentions": [],
        "body": body,
        "replyTo": item["message"],
        "requestId": item["request"],
    }
    if len(encode(post)) > MAX_BODY:
        raise OperationError("invalid_plan" if "guided" in body else "invalid_payload")
    _, message = store._post_in_transaction(principal, post, frozenset({"guided-conversation"}))
    message_id = str(message["messageId"])
    store.inject("agent_ops_after_post")
    Ledger(store)._advance_delivery(
        delivery, "answered", attester="manager", outcome_message=message_id
    )
    return {"message_id": message_id}


def _apply(
    store: Store,
    session_id: str,
    delivery_id: str,
    op: AgentOperation,
    payload: Object,
    via: Binding,
) -> OperationResult:
    expected = binding_for(op)
    if via == "spool":
        raise OperationError("unsupported")
    if via != expected:
        raise OperationError("wrong_operation")
    session = store.row(
        """SELECT s.*, e.scope FROM sessions AS s JOIN endpoints AS e ON e.id = s.endpoint
           WHERE s.id = ?""",
        session_id,
    )
    delivery = store.row(
        "SELECT * FROM deliveries WHERE id = ? AND session = ?", delivery_id, session_id
    )
    if session is None or delivery is None:
        raise OperationError("unknown_request")
    if session["kind"] != "managed":
        raise OperationError("unsupported")
    grant = json.loads(delivery["allowed_ops"])
    now = utc_now()
    closed = (
        session["active_delivery"] != delivery_id
        or delivery["state"] in terminal_deliveries()
        or timestamp(delivery["expires"]) <= timestamp(now)
    )
    if op == "start_guide" and (closed or _turn_ended(store, delivery_id)):
        raise OperationError("request_closed")
    if delivery["kind"] != "request" or op not in grant:
        raise OperationError("wrong_operation")
    digest = operation_digest(op, payload)
    if op == "answer" and "guide" in payload and "start_guide" not in grant:
        raise OperationError("wrong_operation")
    receipt = store.row(
        """SELECT input_digest, result FROM agent_operation_receipts
           WHERE delivery = ? AND operation = ?""",
        delivery_id,
        op,
    )
    if receipt is not None and op == "answer":
        if receipt["input_digest"] != digest:
            raise OperationError("already_answered")
        return cast(OperationResult, json.loads(receipt["result"]))
    if closed:
        raise OperationError("request_closed")
    if delivery["state"] not in {"delivered", "read"} or (
        op == "answer" and delivery["state"] != "read"
    ):
        raise OperationError("wrong_operation")

    principal = Principal(session["endpoint"], "agent", session["scope"])
    item, request, topic = _request(store, delivery_id, principal)
    if receipt is not None:
        if receipt["input_digest"] != digest:
            raise OperationError("already_answered")
        return cast(OperationResult, json.loads(receipt["result"]))
    staged = None
    if op == "start_guide":
        guide = checked_guide(
            payload["plan"],
            request=request,
            endpoint=principal.endpoint_id,
            kind=payload["kind"],
            source_payload=payload,
            folder=session["folder"],
        )
        _pin_sources(store, topic, guide)
        staged = encode(guide.body)
        result: OperationResult = {"message_id": None}
    else:
        result = _answer(store, principal, delivery_id, payload, digest, item, request, topic)
    store.run(
        """INSERT INTO agent_operation_receipts(delivery, operation, input_digest, result, guide, committed)
           VALUES (?, ?, ?, ?, ?, ?)""",
        delivery_id,
        op,
        digest,
        encode(result),
        staged,
        now,
    )
    store.inject("agent_ops_before_commit")
    return result


def apply_to_store(
    store: Store,
    session_id: str,
    delivery_id: str,
    op: AgentOperation,
    input: AnswerInput | StartGuideInput,
    key: str,
    via: Binding,
) -> OperationResult:
    """Apply one operation under the same write transaction as its receipt."""

    # The outcome is scoped to canonical input. Client-provided keys grant no authority.
    del key
    try:
        with store.condition, store.write():
            return _apply(store, session_id, delivery_id, op, cast(Object, input), via)
    except WireError as error:
        if error.code in {"forbidden", "not_found"}:
            raise OperationError("not_member") from error
        if error.code == "unsupported_capability":
            raise OperationError("unsupported") from error
        if error.code == "invalid_request":
            raise OperationError("invalid_payload") from error
        raise OperationError("request_closed") from error
