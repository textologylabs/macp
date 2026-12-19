"""The serialized writer for connector turns and their durable evidence."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Collection, Sequence
from collections.abc import Set as AbstractSet
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from importlib.resources import files
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from macpd.sessions.adapter import valid_level
from macpd.store.kernel import Principal
from macpd.store.wire import (
    MAX_INTEGER,
    WireError,
    encode,
    forbidden,
    identifier,
    invalid,
    missing,
    utc_now,
)

from .permissions import classify

if TYPE_CHECKING:
    from macpd.store.kernel import Store

Object = dict[str, Any]


@cache
def transitions(name: str) -> Object:
    return cast(
        Object, json.loads(files("macpd.api").joinpath(f"{name}-transitions.json").read_bytes())
    )


@cache
def terminal_deliveries() -> frozenset[str]:
    return frozenset(
        state
        for state, rules in transitions("delivery")["states"].items()
        if "terminalFact" in rules
    )


def delivery_ordinal() -> int:
    return cast(int, transitions("delivery")["factOrdinals"]["delivery"])


TURN_KINDS = frozenset(("accepted", "text", "activity", "permission", "usage", "ended"))


def conflict() -> WireError:
    return WireError(409, "ledger_conflict", "This operation is unavailable in the current state.")


def timestamp(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(
            value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value
        )
        if result.utcoffset() is not None:
            return result
    except (ValueError, TypeError, AttributeError):
        pass
    raise invalid()


def utc_timestamp(value: str) -> str:
    return (
        timestamp(value)
        .astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@cache
def _event_schema() -> Object:
    return cast(Object, json.loads(files("macpd.api").joinpath("turn-event.json").read_bytes()))


def _known_reason(reason: str | None) -> bool:
    return reason in _event_schema()["$defs"]["reason"]["enum"]


def _event_payload(kind: str, payload: Object) -> Object:
    schema = _event_schema()
    rules = schema["properties"][kind] if kind == "accepted" else schema["$defs"][kind]
    if not isinstance(payload, dict) or not set(rules.get("required", [])) <= payload.keys():
        raise invalid()
    properties = rules["properties"]
    payload = {key: value for key, value in payload.items() if key in properties}
    for key, value in payload.items():
        field = properties[key]
        if "$ref" in field and not _known_reason(value):
            raise invalid()
        if "enum" in field and value not in field["enum"]:
            raise invalid()
        if field.get("type") == "string" and (
            not isinstance(value, str) or len(value) < field.get("minLength", 0)
        ):
            raise invalid()
        if field.get("type") == "object" and not isinstance(value, dict):
            raise invalid()
    if kind == "activity":
        identifier(payload["id"])
        if "verifiedEffect" in payload:
            effect = payload["verifiedEffect"].get("summary")
            if not isinstance(effect, str) or not effect.strip():
                raise invalid()
    if kind == "usage":
        payload["figures"] = _usage_figures(payload)
    return payload


def _usage_figures(payload: Object) -> Object:
    source, figures = payload.get("source"), payload.get("figures")
    counters = {
        "inputTokens",
        "outputTokens",
        "cacheReadTokens",
        "cacheWriteTokens",
        "contextTokens",
    }
    if (
        not isinstance(source, str)
        or not source.strip()
        or payload.get("scope") not in {"turn", "snapshot", "cumulative"}
        or not isinstance(figures, dict)
        or not counters | {"costUsd"} <= figures.keys()
    ):
        raise invalid()
    if any(
        figures[key] is not None
        and (type(figures[key]) is not int or not 0 <= figures[key] <= MAX_INTEGER)
        for key in counters
    ):
        raise invalid()
    cost = figures["costUsd"]
    if cost is not None and (
        type(cost) not in {int, float}
        or cost < 0
        or cost > float.fromhex("0x1.fffffffffffffp+1023")
        or (type(cost) is float and not math.isfinite(cost))
    ):
        raise invalid()
    keys = _event_schema()["$defs"]["usage"]["properties"]["figures"]["required"]
    return {key: figures[key] for key in keys}


@dataclass(frozen=True)
class DeliveryItem:
    message: str
    request: str | None = None
    pairing: str | None = None
    hold_owner: str | None = None
    hold_action: str | None = None


class Ledger:
    """Use Store's condition to serialize a handle and SQLite to serialize across handles."""

    def __init__(self, store: Store, *, clock: Callable[[], str] = utc_now) -> None:
        self.store = store
        self._clock = clock

    def _now(self) -> str:
        return utc_timestamp(self._clock())

    def _session(self, session_id: str) -> sqlite3.Row:
        row = self.store.row("SELECT * FROM sessions WHERE id = ?", session_id)
        if row is None:
            raise missing()
        return row

    def _delivery(self, delivery_id: str) -> sqlite3.Row:
        row = self.store.row("SELECT * FROM deliveries WHERE id = ?", delivery_id)
        if row is None:
            raise missing()
        return row

    def create_delivery(
        self,
        session_id: str,
        kind: str,
        items: Sequence[DeliveryItem],
        expires: str,
        *,
        retry_of: str | None = None,
        allowed_ops: Collection[str] | None = None,
        in_transaction: bool = False,
        allow_expired: bool = False,
    ) -> sqlite3.Row:
        if kind not in {"request", "pair", "approval", "decision"} or not items:
            raise invalid()
        with self.store.condition, nullcontext() if in_transaction else self.store.write():
            session = self._session(session_id)
            now = self._now()
            expires = utc_timestamp(expires)
            if (expires <= now and not allow_expired) or session["state"] in transitions("session")[
                "terminal"
            ]:
                raise conflict()
            delivery_id = uuid4().hex
            attempt = 1
            supported = (
                {"answer", "start_guide"}
                if kind == "request" and session["kind"] == "managed"
                else set()
            )
            grant = supported & {"answer"} if allowed_ops is None else set(allowed_ops)
            if not grant <= supported:
                raise invalid()
            if retry_of is not None:
                previous = self._delivery(retry_of)
                if (
                    previous["session"] != session_id
                    or previous["kind"] != kind
                    or previous["state"] not in {"failed", "expired"}
                    or self.store.row("SELECT 1 FROM deliveries WHERE retry_of = ?", retry_of)
                ):
                    raise conflict()
                old_items = self.store.rows(
                    "SELECT message, request, pairing, hold_owner, hold_action "
                    "FROM delivery_items WHERE delivery = ? ORDER BY ordinal",
                    retry_of,
                )
                if [DeliveryItem(*row) for row in old_items] != list(items):
                    raise conflict()
                attempt = previous["attempt"] + 1
                previous_grant = set(json.loads(previous["allowed_ops"]))
                if allowed_ops is None:
                    grant = previous_grant
                elif not grant <= previous_grant:
                    raise conflict()
            self.store.run(
                """INSERT INTO deliveries(id, session, kind, state, created, expires, attempt, retry_of,
                                           allowed_ops)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                delivery_id,
                session_id,
                kind,
                transitions("delivery")["initial"],
                now,
                expires,
                attempt,
                retry_of,
                encode(sorted(grant)),
            )
            first_item = transitions("delivery")["factOrdinals"]["firstItem"]
            conversation = None
            for ordinal, item in enumerate(items, first_item):
                current = self._create_item(session, delivery_id, kind, ordinal, item)
                if conversation not in (None, current):
                    raise invalid()
                conversation = current
            self.store.inject("ledger_before_commit")
            return self._delivery(delivery_id)

    def _create_item(
        self, session: sqlite3.Row, delivery: str, kind: str, ordinal: int, item: DeliveryItem
    ) -> str:
        message = self.store.row(
            """SELECT m.*, t.conversation, c.kind AS conversation_kind
               FROM messages AS m JOIN topics AS t ON t.id = m.topic
               JOIN conversations AS c ON c.id = t.conversation WHERE m.id = ?""",
            item.message,
        )
        if message is None:
            raise missing()
        conversation = message["conversation"]
        if session["conversation"] != conversation and (
            session["kind"] == "attached" or message["conversation_kind"] != "room"
        ):
            raise missing()
        member = self.store.member(session["endpoint"], conversation)
        if (
            member is None
            or member["since"] > message["serial"]
            or not self.store.rooms.fork_visible(message["id"], member["since"])
        ):
            raise missing()
        revision = json.loads(message["payload"])["revision"]
        if kind == "request" or item.request is not None:
            request = self.store.row(
                """SELECT 1 FROM request_details AS r JOIN obligations AS o USING(message, recipient)
                   WHERE r.id = ? AND r.message = ? AND r.recipient = ? AND o.epoch = ?""",
                item.request,
                item.message,
                session["endpoint"],
                member["epoch"],
            )
            if request is None:
                raise missing()
        if kind == "approval" or item.hold_owner is not None or item.hold_action is not None:
            hold = self.store.row(
                """SELECT 1 FROM action_holds WHERE owner = ? AND action = ? AND message = ?
                   AND revision = ? AND viewer = ? AND viewer_epoch = ?""",
                item.hold_owner,
                item.hold_action,
                item.message,
                revision,
                session["endpoint"],
                member["epoch"],
            )
            if hold is None:
                raise missing()
        self.store.run(
            """INSERT INTO delivery_items(delivery, ordinal, request, message, pairing, hold_owner,
                                           hold_action, message_revision, recipient_epoch)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            delivery,
            ordinal,
            item.request,
            item.message,
            item.pairing,
            item.hold_owner,
            item.hold_action,
            revision,
            member["epoch"],
        )
        return str(conversation)

    def _agent_originated(self, delivery: sqlite3.Row) -> bool:
        return (
            delivery["kind"] == "request"
            and self.store.row(
                """SELECT 1 FROM delivery_items AS i JOIN messages AS m ON m.id = i.message
               JOIN endpoints AS author ON author.id = m.sender
               WHERE i.delivery = ? AND author.trust <> 'owner'""",
                delivery["id"],
            )
            is not None
        )

    def _hold_reason(self, session: sqlite3.Row, delivery: sqlite3.Row) -> str | None:
        if self._agent_originated(delivery):
            return "agent-budget"
        if session["state"] == "blocked":
            return "blocked"
        return self._slot_conflict(session)

    def managed_request_current(self, session: sqlite3.Row, item: sqlite3.Row) -> bool:
        """Check both sides of the original request against live membership."""
        principal = self.store.principal(session["endpoint"])
        if principal is None:
            return False
        try:
            message = self.store.message_row(principal, item["message"])
            recipient = self.store.access(principal, message["conversation"])
        except WireError:
            return False
        if (
            message["conversation"] != session["conversation"]
            or message["sender"] == session["endpoint"]
        ):
            return False
        direct = self.store.row(
            "SELECT 1 FROM conversations WHERE id = ? AND kind = 'direct' AND state = 'open'",
            message["conversation"],
        )
        requester = self.store.member(message["sender"], message["conversation"])
        request = self.store.row(
            """SELECT r.requester_epoch, o.epoch, o.state FROM request_details AS r
               JOIN obligations AS o USING(message, recipient)
               WHERE r.id = ? AND r.message = ? AND r.recipient = ?""",
            item["request"],
            item["message"],
            session["endpoint"],
        )
        return bool(
            direct is not None
            and requester is not None
            and request is not None
            and requester["epoch"] == request["requester_epoch"]
            and recipient["epoch"] == request["epoch"] == item["recipient_epoch"]
            and request["state"] == "pending"
            and json.loads(message["payload"])["revision"] == item["message_revision"]
        )

    def claim_managed_handoff(
        self,
        delivery_id: str,
        *,
        allowed_ops: Collection[str] | None = None,
    ) -> bool:
        """Reserve one native submission, without attesting driver acceptance."""
        with self.store.condition, self.store.write():
            delivery = self._delivery(delivery_id)
            session = self._session(delivery["session"])
            if (
                session["kind"] != "managed"
                or session["state"] != "ready"
                or session["native_id"] is None
                or delivery["state"] != "queued"
                or self.handoff_at(delivery_id) is not None
            ):
                return False
            now = self._now()
            if delivery["expires"] <= now:
                self._advance_delivery(delivery_id, "expired", attester="manager")
                return False
            items = self.store.rows("SELECT * FROM delivery_items WHERE delivery = ?", delivery_id)
            if (
                self._agent_originated(delivery)
                or not items
                or any(not self.managed_request_current(session, item) for item in items)
            ):
                self._advance_delivery(delivery_id, "cancelled", attester="manager")
                return False
            if allowed_ops is not None:
                grant = set(allowed_ops)
                if not grant <= set(json.loads(delivery["allowed_ops"])):
                    raise conflict()
                self.store.run(
                    "UPDATE deliveries SET allowed_ops = ? WHERE id = ?",
                    encode(sorted(grant)),
                    delivery_id,
                )
            self.store.run(
                "INSERT INTO managed_handoffs(delivery, handed_at) VALUES (?, ?)", delivery_id, now
            )
            self.store.inject("ledger_before_commit")
            return True

    def handoff_at(self, delivery_id: str) -> str | None:
        row = self.store.row(
            "SELECT handed_at FROM managed_handoffs WHERE delivery = ?", delivery_id
        )
        return row["handed_at"] if row is not None else None

    def record_managed_stop(self, delivery_id: str, reason: str, at: str) -> bool:
        """Persist the first stop intent in the caller's transaction."""
        if reason not in {"app-quit", "interrupted", "timeout"}:
            raise invalid()
        if (
            self.handoff_at(delivery_id) is None
            or self._delivery(delivery_id)["state"] in terminal_deliveries()
        ):
            raise conflict()
        if self.managed_stop(delivery_id) is not None:
            return False
        self.store.run(
            "UPDATE managed_handoffs SET stop_reason = ?, stop_at = ? WHERE delivery = ?",
            reason,
            utc_timestamp(at),
            delivery_id,
        )
        self._cancel_delivery_permissions(delivery_id, self._now())
        return True

    def managed_stop(self, delivery_id: str) -> tuple[str, str] | None:
        row = self.store.row(
            "SELECT stop_reason, stop_at FROM managed_handoffs WHERE delivery = ?", delivery_id
        )
        return (
            (row["stop_reason"], row["stop_at"]) if row and row["stop_reason"] is not None else None
        )

    def adapter_sequence(self, delivery_id: str) -> int:
        row = self.store.row(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM native_turn_events WHERE delivery = ?",
            delivery_id,
        )
        assert row is not None
        return int(row["seq"])

    def record_adapter_event(
        self,
        delivery_id: str,
        seq: int,
        at: str,
        kind: str,
        payload: Object,
    ) -> bool:
        """Journal serial native evidence in the caller's transaction."""
        at, data = utc_timestamp(at), encode(payload, sort_keys=True)
        if (
            type(seq) is not int
            or not 1 <= seq <= MAX_INTEGER
            or kind not in (TURN_KINDS | {"permission-withdrawn"})
        ):
            raise invalid()
        if existing := self.store.row(
            "SELECT at, kind, payload FROM native_turn_events WHERE delivery = ? AND seq = ?",
            delivery_id,
            seq,
        ):
            if tuple(existing) == (at, kind, data):
                return False
            raise conflict()
        if (
            self.handoff_at(delivery_id) is None
            or self._delivery(delivery_id)["state"] in terminal_deliveries()
            or seq != self.adapter_sequence(delivery_id) + 1
            or self.store.row(
                "SELECT 1 FROM native_turn_events WHERE delivery = ? AND kind = 'ended'",
                delivery_id,
            )
        ):
            raise conflict()
        self.store.run(
            "INSERT INTO native_turn_events(delivery, seq, at, kind, payload) VALUES (?, ?, ?, ?, ?)",
            delivery_id,
            seq,
            at,
            kind,
            data,
        )
        return True

    def pending_adapter_events(self, delivery_id: str) -> list[sqlite3.Row]:
        return self.store.rows(
            "SELECT * FROM native_turn_events WHERE delivery = ? AND applied = 0 ORDER BY seq",
            delivery_id,
        )

    def apply_adapter_event(self, delivery_id: str, seq: int) -> None:
        """Mark the next event projected, committing with its effects."""
        row = self.store.row(
            "SELECT MIN(seq) AS seq FROM native_turn_events WHERE delivery = ? AND applied = 0",
            delivery_id,
        )
        if row is None or row["seq"] != seq:
            raise conflict()
        self.store.run(
            "UPDATE native_turn_events SET applied = 1 WHERE delivery = ? AND seq = ?",
            delivery_id,
            seq,
        )

    def _slot_conflict(self, session: sqlite3.Row) -> str | None:
        slot = transitions("delivery")["slot"]
        placeholders = ",".join("?" for _ in slot["owningStates"])
        rows = self.store.rows(
            f"""SELECT d.session, s.kind FROM deliveries AS d JOIN sessions AS s ON s.id = d.session
                WHERE d.slot_released = 0 AND d.state IN ({placeholders})""",
            *slot["owningStates"],
        )
        if sum(row["session"] == session["id"] for row in rows) >= slot["perSessionLimit"]:
            return "outstanding"
        if (
            session["kind"] == "managed"
            and sum(row["kind"] == "managed" for row in rows) >= slot["managedGlobalLimit"]
        ):
            return "slot"
        return None

    def _committed_reply(
        self, delivery: sqlite3.Row, session: sqlite3.Row, outcome: str | None
    ) -> bool:
        return (
            self.store.row(
                """SELECT 1 FROM delivery_items AS i
               JOIN request_details AS r ON r.id = i.request AND r.message = i.message
               JOIN obligations AS o ON o.message = i.message AND o.recipient = r.recipient
               JOIN messages AS source ON source.id = i.message
               JOIN messages AS reply ON reply.id = r.resolution_message
               WHERE i.delivery = ? AND r.recipient = ? AND o.epoch = i.recipient_epoch
                 AND o.state = 'answered' AND r.resolved IS NOT NULL
                 AND reply.id = ? AND reply.sender = r.recipient AND reply.topic = source.topic""",
                delivery["id"],
                session["endpoint"],
                outcome,
            )
            is not None
        )

    def _committed_disposition(
        self, delivery: sqlite3.Row, session: sqlite3.Row, outcome: str | None
    ) -> bool:
        if delivery["kind"] == "approval":
            return (
                self.store.row(
                    """SELECT 1 FROM delivery_items AS i
                   JOIN action_holds AS h ON h.owner = i.hold_owner AND h.action = i.hold_action
                   WHERE i.delivery = ? AND h.message = i.message AND h.revision = i.message_revision
                     AND h.viewer = ? AND h.viewer_epoch = i.recipient_epoch
                     AND h.condition = 'approval' AND h.state IN ('eligible', 'claimed')""",
                    delivery["id"],
                    session["endpoint"],
                )
                is not None
            )
        return self._committed_reply(delivery, session, outcome)

    def advance_delivery(
        self,
        delivery_id: str,
        state: str,
        *,
        attester: str,
        held_reason: str | None = None,
        failure: str | None = None,
        outcome_message: str | None = None,
        route_ref: str | None = None,
    ) -> sqlite3.Row:
        with self.store.condition, self.store.write():
            updated = self._advance_delivery(
                delivery_id,
                state,
                attester=attester,
                held_reason=held_reason,
                failure=failure,
                outcome_message=outcome_message,
                route_ref=route_ref,
            )
            self.store.inject("ledger_before_commit")
            return updated

    def _advance_delivery(
        self,
        delivery_id: str,
        state: str,
        *,
        attester: str,
        held_reason: str | None = None,
        failure: str | None = None,
        outcome_message: str | None = None,
        route_ref: str | None = None,
    ) -> sqlite3.Row:
        delivery = self._delivery(delivery_id)
        session = self._session(delivery["session"])
        previous = delivery["state"]
        states = transitions("delivery")["states"]
        if state not in states[previous]["next"]:
            raise conflict()
        if (state == "failed" and not _known_reason(failure)) or (
            failure is not None
            and (state not in {"failed", "cancelled"} or not _known_reason(failure))
        ):
            raise invalid()
        contract = transitions("delivery")
        guards, slot = contract["guards"], contract["slot"]
        if (
            failure == contract["interruption"]["reason"]
            and state != contract["interruption"]["state"]
        ):
            raise conflict()
        quit_rule = contract["appQuit"]
        if failure in {quit_rule["managedAfterHandoff"]["reason"], "service-restart"} and (
            state != quit_rule["managedAfterHandoff"]["state"]
            or session["kind"] != "managed"
            or previous in quit_rule["preserveBeforeHandoff"]
            and not (
                previous == "queued"
                and quit_rule["queuedAfterHandoff"]
                and self.handoff_at(delivery_id) is not None
            )
        ):
            raise conflict()
        kind = session["kind"]
        now = self._now()
        if state == "held":
            valid = guards["held"][kind]
            observed = self._hold_reason(session, delivery)
            if held_reason not in valid or held_reason != observed:
                raise conflict()
        elif held_reason is not None:
            raise invalid()
        if previous == "held" and state == "pending":
            observed = self._hold_reason(session, delivery)
            if delivery["held_reason"] is not None and delivery["held_reason"] == observed:
                raise conflict()
        if state == slot["acquireOnEntry"] and (
            session["state"] in {"blocked", *transitions("session")["terminal"]}
            or self._hold_reason(session, delivery) is not None
        ):
            raise conflict()
        if state == "answered":
            rule = guards["answered"]
            if delivery["kind"] not in rule["kinds"] or (
                rule["requiresCommittedReply"]
                and not self._committed_reply(delivery, session, outcome_message)
            ):
                raise conflict()
        if state == "declined" and kind not in guards["declined"]["adapters"]:
            raise conflict()
        if state == "resolved":
            rule = guards["resolved"]
            if delivery["kind"] not in rule["kinds"] or (
                rule["requiresCommittedDisposition"]
                and not self._committed_disposition(delivery, session, outcome_message)
            ):
                raise conflict()
        if state == "expired":
            if timestamp(now) < timestamp(delivery["expires"]):
                raise conflict()
            if previous in {"delivered", "read"}:
                rule = guards["expiredAfterAcceptance"]
                if kind not in rule["adapters"] or (
                    rule["requiresReleasedSlot"] and not delivery["slot_released"]
                ):
                    raise conflict()
        if outcome_message is not None and (
            state not in {"answered", "resolved"}
            or not self._committed_reply(delivery, session, outcome_message)
        ):
            raise conflict()
        terminal = state in terminal_deliveries()
        self.store.run(
            """UPDATE deliveries SET state = ?, held_reason = ?, failure = ?, outcome_message = ?,
               route_ref = COALESCE(?, route_ref), slot_released = ?,
               started = CASE WHEN ? THEN COALESCE(started, ?) ELSE started END WHERE id = ?""",
            state,
            held_reason,
            failure,
            outcome_message,
            route_ref,
            bool(delivery["slot_released"] or (terminal and slot["releaseOnTerminal"])),
            state == "delivered",
            now,
            delivery_id,
        )
        if state in {"queued", "delivered", "read"} or terminal:
            fact = states[state].get("terminalFact", state)
            self._record_fact(delivery_id, delivery_ordinal(), fact, attester, None, now)
        if terminal:
            self._cancel_delivery_permissions(delivery_id, now)
        return self._delivery(delivery_id)

    def release_stalled_slot(self, delivery_id: str) -> None:
        with self.store.condition, self.store.write():
            delivery = self._delivery(delivery_id)
            session = self._session(delivery["session"])
            state = delivery["state"]
            evidence = self.store.row(
                "SELECT at FROM delivery_facts WHERE delivery = ? AND ordinal = ? AND fact = ?",
                delivery_id,
                delivery_ordinal(),
                state,
            )
            if (
                not transitions("delivery")["slot"]["attachedStallReleasesWithoutTransition"]
                or session["kind"] != "attached"
                or state not in {"delivered", "read"}
                or evidence is None
                or timestamp(self._now()) - timestamp(evidence["at"]) < timedelta(minutes=10)
            ):
                raise conflict()
            self.store.run("UPDATE deliveries SET slot_released = 1 WHERE id = ?", delivery_id)

    def _record_fact(
        self, delivery: str, ordinal: int, fact: str, attester: str, detail: Any, now: str
    ) -> None:
        self.store.run(
            """INSERT INTO delivery_facts(delivery, ordinal, fact, at, attester, detail)
               VALUES (?, ?, ?, ?, ?, ?)""",
            delivery,
            ordinal,
            identifier(fact),
            now,
            identifier(attester),
            encode(detail) if detail is not None else None,
        )

    def record_fact(
        self, delivery_id: str, ordinal: int, fact: str, attester: str, detail: Any = None
    ) -> None:
        if type(ordinal) is not int or not delivery_ordinal() <= ordinal <= MAX_INTEGER:
            raise invalid()
        with self.store.condition, self.store.write():
            self._delivery(delivery_id)
            if ordinal == delivery_ordinal() and fact in transitions("delivery")["states"]:
                raise conflict()
            if (
                ordinal != delivery_ordinal()
                and self.store.row(
                    "SELECT 1 FROM delivery_items WHERE delivery = ? AND ordinal = ?",
                    delivery_id,
                    ordinal,
                )
                is None
            ):
                raise missing()
            if self.store.row(
                "SELECT 1 FROM delivery_facts WHERE delivery = ? AND ordinal = ? AND fact = ?",
                delivery_id,
                ordinal,
                fact,
            ):
                raise conflict()
            self._record_fact(delivery_id, ordinal, fact, attester, detail, self._now())

    def _event(self, delivery: str, kind: str, payload: Object, now: str) -> Object:
        latest = self.store.row(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM turn_events WHERE delivery = ?", delivery
        )
        assert latest is not None
        seq = latest["seq"] + 1
        if seq > MAX_INTEGER:
            raise conflict()
        self.store.run(
            "INSERT INTO turn_events(delivery, seq, at, kind, payload) VALUES (?, ?, ?, ?, ?)",
            delivery,
            seq,
            now,
            kind,
            encode(payload),
        )
        self.store.run(
            "UPDATE sessions SET last_active_at = ? WHERE id = (SELECT session FROM deliveries WHERE id = ?)",
            now,
            delivery,
        )
        return {"deliveryId": delivery, "seq": seq, "at": now, "kind": kind, kind: payload}

    def record_managed_usage(self, delivery_id: str, payload: Object | None) -> None:
        """Store one validated raw usage sample within the caller's transaction."""
        self._write_usage(
            delivery_id, _event_payload("usage", payload) if payload is not None else None
        )

    def _write_usage(self, delivery_id: str, payload: Object | None) -> None:
        values = (
            (encode(payload["figures"]), payload["source"], payload["scope"])
            if payload is not None
            else (None, None, None)
        )
        self.store.run(
            "UPDATE deliveries SET usage = ?, usage_source = ?, usage_scope = ? WHERE id = ?",
            *values,
            delivery_id,
        )

    def append_event(self, delivery_id: str, kind: str, payload: Object) -> Object:
        if kind not in TURN_KINDS - {"permission"}:
            raise invalid()
        payload = _event_payload(kind, payload)
        with self.store.condition, self.store.write():
            delivery = self._delivery(delivery_id)
            session = self._session(delivery["session"])
            if (
                delivery["state"] in terminal_deliveries()
                or self.store.row(
                    "SELECT 1 FROM turn_events WHERE delivery = ? AND kind = 'ended'", delivery_id
                )
                is not None
            ):
                raise conflict()
            if delivery["state"] not in {"delivered", "read"} and not (
                delivery["state"] == "queued"
                and kind == "ended"
                and payload.get("outcome") in {"failed", "interrupted"}
            ):
                raise conflict()
            if kind == "accepted":
                evidence = payload.get("evidence", "delivered")
                if (
                    evidence not in {"delivered", "read"}
                    or evidence == "read"
                    and session["kind"] != "attached"
                    or self.store.row(
                        "SELECT 1 FROM delivery_facts WHERE delivery = ? AND ordinal = ? AND fact = ?",
                        delivery_id,
                        delivery_ordinal(),
                        evidence,
                    )
                    is None
                ):
                    raise conflict()
            if kind == "ended":
                self._cancel_delivery_permissions(delivery_id, self._now())
            if kind == "usage":
                self._write_usage(delivery_id, payload)
            event = self._event(delivery_id, kind, payload, self._now())
            self.store.inject("ledger_before_commit")
            return event

    def advance_session(
        self,
        session_id: str,
        state: str,
        *,
        delivery_id: str | None = None,
        reason: str | None = None,
        detail: str | None = None,
    ) -> sqlite3.Row:
        with self.store.condition, self.store.write():
            return self._advance_session(
                session_id, state, delivery_id=delivery_id, reason=reason, detail=detail
            )

    def _advance_session(
        self,
        session_id: str,
        state: str,
        *,
        delivery_id: str | None = None,
        reason: str | None = None,
        detail: str | None = None,
    ) -> sqlite3.Row:
        session = self._session(session_id)
        kind, previous = session["kind"], session["state"]
        if state not in transitions("session")["states"][previous][kind]:
            raise conflict()
        if (state == "blocked" or reason is not None) and not _known_reason(reason):
            raise invalid()
        guards = transitions("session")["guards"]
        active = session["active_delivery"]
        candidate = delivery_id or active
        delivery = self._delivery(candidate) if candidate is not None else None
        if delivery is not None and (
            delivery["session"] != session_id or active not in (None, candidate)
        ):
            raise conflict()

        def accepted() -> bool:
            return (
                delivery is not None
                and delivery["state"] in {"delivered", "read"}
                and (
                    self.store.row(
                        "SELECT 1 FROM delivery_facts WHERE delivery = ? AND ordinal = ? AND fact = 'delivered'",
                        candidate,
                        delivery_ordinal(),
                    )
                    is not None
                )
            )

        if kind == "managed":
            if (
                state == "ready"
                and guards["managedReadyRequiresCheck"]
                and not session["check_passed"]
            ):
                raise conflict()
            if (
                state == "waiting-permission"
                and guards["managedWaitingRequiresActiveDeliveryAndOpenPermission"]
            ):
                if (
                    not accepted()
                    or active != candidate
                    or self.store.row(
                        """SELECT 1 FROM permission_requests WHERE session = ? AND delivery = ?
                       AND state = 'pending' AND julianday(expires) > julianday(?)""",
                        session_id,
                        active,
                        self._now(),
                    )
                    is None
                ):
                    raise conflict()
            if previous in {"working", "waiting-permission"} and state not in {
                "working",
                "waiting-permission",
            }:
                if guards["managedExitTurnRequiresTerminalDelivery"] and (
                    delivery is None
                    or active != candidate
                    or delivery["state"] not in terminal_deliveries()
                ):
                    raise conflict()
            if state == "working" and (
                not accepted()
                or self.store.row(
                    "SELECT 1 FROM permission_requests WHERE delivery = ? AND state = 'pending'",
                    candidate,
                )
            ):
                raise conflict()
        else:
            if (
                state == "ready"
                and guards["attachedReadyRequiresConsentAndListening"]
                and (not session["consent_granted"] or not session["listening"])
            ):
                raise conflict()
            if (
                state == "working"
                and guards["attachedWorkingRequiresConsentAndUnresolvedAcceptedDelivery"]
                and (not session["consent_granted"] or not accepted())
            ):
                raise conflict()
        self.store.run(
            "UPDATE sessions SET state = ?, state_at = ?, reason = ?, detail = ?, active_delivery = ? WHERE id = ?",
            state,
            self._now(),
            reason,
            detail,
            candidate if state in {"working", "waiting-permission"} else None,
            session_id,
        )
        return self._session(session_id)

    def create_session(
        self,
        principal: Principal,
        *,
        connector: str,
        adapter: str,
        kind: str,
        endpoint: str,
        conversation: str,
        name: str,
        folder: str,
        profile: str,
        permissions: str,
        check_passed: bool = False,
        reason: str | None = None,
        detail: str | None = None,
        native_id: str | None = None,
        tool_version: str | None = None,
        model_requested: str | None = None,
        brief: str | None = None,
        session_id: str | None = None,
        driver_version: str | None = None,
        declared_capabilities: Object | None = None,
    ) -> sqlite3.Row:
        """Provision an already-bound endpoint after the manager's initial check."""
        if (
            kind not in transitions("session")["initial"]
            or profile not in ({"own"} if kind == "attached" else {"personal", "neutral"})
            or not valid_level(permissions)
        ):
            raise invalid()
        with self.store.condition, self.store.write():
            actor = self._human(principal)
            self.store.access(actor, conversation)
            agent = self.store.row("SELECT trust, scope FROM endpoints WHERE id = ?", endpoint)
            if (
                agent is None
                or agent["trust"] == "owner"
                or agent["scope"] not in (None, conversation)
                or self.store.member(endpoint, conversation) is None
            ):
                raise missing()
            if self.store.row("SELECT 1 FROM sessions WHERE endpoint = ?", endpoint):
                raise conflict()
            initial = transitions("session")["initial"][kind]
            if kind == "managed":
                state = initial["checkPassed" if check_passed else "checkFailed"]
                if (state == "blocked" or reason is not None) and not _known_reason(reason):
                    raise invalid()
            else:
                state = initial["consentPending"]
            now = self._now()
            session_id = "ses_" + uuid4().hex if session_id is None else session_id
            if (
                len(session_id) != 36
                or not session_id.startswith("ses_")
                or any(char not in "0123456789abcdef" for char in session_id[4:])
            ):
                raise invalid()
            if self.store.row("SELECT 1 FROM sessions WHERE id = ?", session_id):
                raise conflict()
            self.store.run(
                """INSERT INTO sessions(id, connector, adapter, kind, endpoint, conversation, name,
                   folder, profile, permissions, state, state_at, created, owner, check_passed,
                   reason, detail, native_id, tool_version, model_requested, brief,
                   driver_version, declared_capabilities)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                session_id,
                connector,
                adapter,
                kind,
                endpoint,
                conversation,
                name,
                folder,
                profile,
                permissions,
                state,
                now,
                now,
                actor.endpoint_id,
                kind == "managed" and check_passed,
                reason,
                detail,
                native_id,
                tool_version,
                model_requested,
                brief,
                driver_version,
                encode(declared_capabilities or {}),
            )
            return self._session(session_id)

    def bind_managed_native(
        self,
        session_id: str,
        native_id: str,
        *,
        expected_native_id: str | None = None,
        driver_version: str | None = None,
        declared_capabilities: Object | None = None,
    ) -> sqlite3.Row:
        with self.store.condition, self.store.write():
            session = self._session(session_id)
            if (
                session["kind"] != "managed"
                or session["native_id"] != expected_native_id
                or session["state"] in transitions("session")["terminal"]
                or not native_id
            ):
                raise conflict()
            self.store.run(
                """UPDATE sessions SET native_id = ?, driver_version = COALESCE(?, driver_version),
                   declared_capabilities = COALESCE(?, declared_capabilities) WHERE id = ?""",
                native_id,
                driver_version,
                encode(declared_capabilities) if declared_capabilities is not None else None,
                session_id,
            )
            return self._session(session_id)

    def record_managed_check(self, session_id: str, passed: bool, tool_version: str | None) -> None:
        """Record trusted check evidence before asking for ready."""
        with self.store.condition, self.store.write():
            session = self._session(session_id)
            if (
                session["kind"] != "managed"
                or session["state"] in transitions("session")["terminal"]
            ):
                raise conflict()
            self.store.run(
                "UPDATE sessions SET check_passed = ?, tool_version = ? WHERE id = ?",
                bool(passed),
                tool_version,
                session_id,
            )

    def record_attached_presence(
        self,
        session_id: str,
        *,
        consent_granted: bool,
        listening: bool,
    ) -> None:
        """Record manager-observed consent and listening evidence."""
        with self.store.condition, self.store.write():
            session = self._session(session_id)
            if (
                session["kind"] != "attached"
                or session["state"] in transitions("session")["terminal"]
            ):
                raise conflict()
            self.store.run(
                "UPDATE sessions SET consent_granted = ?, listening = ?, last_active_at = ? WHERE id = ?",
                bool(consent_granted),
                bool(listening),
                self._now(),
                session_id,
            )

    def _human(self, principal: Principal) -> Principal:
        actor = self.store.principal(principal.endpoint_id)
        if actor is None or not actor.owner:
            raise forbidden()
        return actor

    def _owner(self, principal: Principal, session: sqlite3.Row) -> Principal:
        actor = self._human(principal)
        if actor.endpoint_id != session["owner"]:
            raise forbidden()
        self.store.access(actor, session["conversation"])
        return actor

    def _permission(self, request_id: str) -> sqlite3.Row:
        row = self.store.row(
            """SELECT p.*, t.conversation AS conversation
               FROM permission_requests AS p JOIN delivery_items AS i ON i.delivery = p.delivery
               JOIN messages AS m ON m.id = i.message JOIN topics AS t ON t.id = m.topic
               WHERE p.id = ? AND i.ordinal = ?""",
            request_id,
            transitions("delivery")["factOrdinals"]["firstItem"],
        )
        if row is None:
            raise missing()
        return row

    def _permission_event(self, row: sqlite3.Row, now: str) -> None:
        payload = {
            "id": row["id"],
            "sessionId": row["session"],
            "deliveryId": row["delivery"],
            "conversationId": row["conversation"],
            "toolCallId": row["tool_call"],
            "tool": row["tool"],
            "summary": row["summary"],
            "state": row["state"],
            "createdAt": row["created"],
            "expiresAt": row["expires"],
            **json.loads(row["input"]),
        }
        if row["suggested_rule"] is not None:
            payload["suggestedRule"] = json.loads(row["suggested_rule"])
        self._event(row["delivery"], "permission", payload, now)

    def open_permission(
        self,
        session_id: str,
        delivery_id: str,
        *,
        tool_call: str,
        tool: str,
        summary: str,
        action: str,
        detail: Object,
        expires: str,
        tool_input: Object | None = None,
        approves: AbstractSet[str] = frozenset(),
        in_transaction: bool = False,
    ) -> sqlite3.Row:
        """Register the driver's pending call, or settle it immediately from a matching rule.

        ``approves`` names the action kinds the session's permission level approves; a
        classified call of such a kind is allowed without a card.
        """
        if not tool.strip() or not summary.strip() or action not in {"edit", "other", "command"}:
            raise invalid()
        with self.store.condition, nullcontext() if in_transaction else self.store.write():
            session = self._session(session_id)
            delivery = self._delivery(delivery_id)
            if (
                session["kind"] != "managed"
                or delivery["session"] != session_id
                or session["active_delivery"] != delivery_id
                or delivery["state"] not in {"delivered", "read"}
                or session["state"] not in {"working", "waiting-permission"}
                or self.store.row(
                    "SELECT 1 FROM turn_events WHERE delivery = ? AND kind = 'ended'", delivery_id
                )
                is not None
            ):
                raise conflict()
            request_id, now = uuid4().hex, self._now()
            expires = utc_timestamp(expires)
            record, suggested = classify(session["folder"], tool, action, detail, tool_input)
            existing = self.store.row(
                "SELECT id FROM permission_requests WHERE session = ? AND delivery = ? AND tool_call = ?",
                session_id,
                delivery_id,
                identifier(tool_call),
            )
            if existing is not None:
                raise conflict()
            matched = None
            if suggested is not None:
                matched = self.store.row(
                    """SELECT id FROM permission_rules WHERE session = ? AND tool = ? AND match = ?
                       ORDER BY created, id LIMIT 1""",
                    session_id,
                    tool,
                    encode(suggested, sort_keys=True),
                )
            if timestamp(expires) <= timestamp(now):
                state = "expired"
            else:
                approved = matched is not None or record["action"]["kind"] in approves
                state = "allowed" if approved else "pending"
            self.store.run(
                """INSERT INTO permission_requests(id, session, delivery, tool_call, tool, input,
                   summary, state, created, expires, decided_at, rule, suggested_rule)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                request_id,
                session_id,
                delivery_id,
                tool_call,
                tool,
                encode(record),
                summary,
                state,
                now,
                expires,
                now if state != "pending" else None,
                matched["id"] if matched is not None and state == "allowed" else None,
                encode(suggested, sort_keys=True) if suggested else None,
            )
            request = self._permission(request_id)
            if state == "pending" and session["state"] == "working":
                self._advance_session(session_id, "waiting-permission", delivery_id=delivery_id)
            self._permission_event(request, now)
            self.store.inject("ledger_before_commit")
            return request

    def _settle_permission(
        self,
        row: sqlite3.Row,
        state: str,
        now: str,
        *,
        actor: str | None = None,
        rule: str | None = None,
        message: str | None = None,
    ) -> sqlite3.Row:
        self.store.run(
            """UPDATE permission_requests SET state = ?, decided_by = ?, decided_at = ?, rule = ?,
               message = ? WHERE id = ?""",
            state,
            actor,
            now,
            rule,
            message,
            row["id"],
        )
        settled = self._permission(row["id"])
        self._permission_event(settled, now)
        return settled

    def withdraw_managed_permission(
        self,
        delivery: str,
        tool_call: str,
        now: str,
    ) -> sqlite3.Row | None:
        """Project a native withdrawal inside the manager's journal transaction."""
        row = self.store.row(
            """SELECT id, session FROM permission_requests
               WHERE delivery = ? AND tool_call = ? AND state = 'pending'""",
            delivery,
            tool_call,
        )
        if row is None:
            return None
        settled = self._settle_permission(row, "cancelled", now)
        self._resume_if_clear(self._session(row["session"]))
        return settled

    def _resume_if_clear(self, session: sqlite3.Row) -> None:
        if session["state"] == "waiting-permission" and not self.store.row(
            "SELECT 1 FROM permission_requests WHERE delivery = ? AND state = 'pending'",
            session["active_delivery"],
        ):
            self._advance_session(session["id"], "working")

    def decide_permission(
        self,
        principal: Principal,
        request_id: str,
        decision: str,
        *,
        remember: bool = False,
        message: str | None = None,
    ) -> sqlite3.Row:
        if decision not in {"allow", "deny"} or (remember and decision != "allow"):
            raise invalid()
        with self.store.condition, self.store.write():
            row = self._permission(request_id)
            session = self._session(row["session"])
            actor = self._owner(principal, session)
            self.store.access(actor, row["conversation"])
            if (
                row["state"] != "pending"
                or session["active_delivery"] != row["delivery"]
                or self.store.row(
                    "SELECT 1 FROM turn_events WHERE delivery = ? AND kind = 'ended'",
                    row["delivery"],
                )
                is not None
            ):
                raise conflict()
            now = self._now()
            if timestamp(now) >= timestamp(row["expires"]):
                settled = self._settle_permission(row, "expired", now)
            else:
                rule = None
                if remember:
                    if row["suggested_rule"] is None:
                        raise conflict()
                    suggested = json.loads(row["suggested_rule"])
                    action = json.loads(row["input"])
                    detail = action["detail"]
                    original = (
                        {"file_path": detail["path"]} if suggested["kind"] == "edit" else None
                    )
                    _, current = classify(
                        session["folder"], row["tool"], suggested["kind"], detail, original
                    )
                    if current != suggested:
                        raise conflict()
                    rule = uuid4().hex
                    self.store.run(
                        """INSERT INTO permission_rules(id, session, tool, match, created, from_request)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        rule,
                        session["id"],
                        row["tool"],
                        row["suggested_rule"],
                        now,
                        request_id,
                    )
                state = "allowed" if decision == "allow" else "denied"
                settled = self._settle_permission(
                    row,
                    state,
                    now,
                    actor=actor.endpoint_id,
                    rule=rule,
                    message=message,
                )
            self._resume_if_clear(session)
            self.store.inject("ledger_before_commit")
            return settled

    def expire_permissions(self) -> list[sqlite3.Row]:
        with self.store.condition, self.store.write():
            now = self._now()
            rows = self.store.rows(
                """SELECT id, session FROM permission_requests WHERE state = 'pending'
                   AND julianday(expires) <= julianday(?) ORDER BY created, id""",
                now,
            )
            settled = [
                self._settle_permission(self._permission(row["id"]), "expired", now) for row in rows
            ]
            for session_id in {row["session"] for row in rows}:
                self._resume_if_clear(self._session(session_id))
            return settled

    def _cancel_delivery_permissions(self, delivery: str, now: str) -> None:
        for row in self.store.rows(
            "SELECT id FROM permission_requests WHERE delivery = ? AND state = 'pending' ORDER BY id",
            delivery,
        ):
            self._settle_permission(self._permission(row["id"]), "cancelled", now)

    def revoke_rule(self, principal: Principal, rule_id: str) -> None:
        with self.store.condition, self.store.write():
            row = self.store.row("SELECT session FROM permission_rules WHERE id = ?", rule_id)
            if row is None:
                raise missing()
            self._owner(principal, self._session(row["session"]))
            self.store.run("DELETE FROM permission_rules WHERE id = ?", rule_id)
