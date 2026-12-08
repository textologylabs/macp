"""Scoped projections of the managed session ledger."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

from macpd.store.wire import IDENTIFIER, MAX_INTEGER, WireError, missing, utc_now

from . import _known_reason, terminal_deliveries, timestamp, transitions

if TYPE_CHECKING:
    from sqlite3 import Row

    from macpd.store.kernel import Object, Principal, Store

_HELD_REASONS = frozenset(
    reason for reasons in transitions("delivery")["guards"]["held"].values() for reason in reasons
)

_ACTIVITY_PAGE_SIZE = 100
_ACTIVITY_TITLES = {
    "command": "Command",
    "edit": "Edit",
    "execute": "Command",
    "read": "Read",
    "search": "Search",
    "fetch": "Fetch",
    "think": "Reasoning",
}
_ITEM_AUTHORITY = """
SELECT i.ordinal, i.message, i.recipient_epoch, i.request, o.epoch, q.requester_epoch,
       q.id AS request_id
FROM delivery_items AS i
LEFT JOIN obligations AS o ON o.message = i.message AND o.recipient = ?
LEFT JOIN request_details AS q ON q.message = o.message AND q.recipient = o.recipient
WHERE i.delivery = ?
"""
_DELIVERY_ROWS = """
SELECT d.*, s.endpoint AS recipient, s.conversation
FROM deliveries AS d JOIN sessions AS s ON s.id = d.session
"""


def _stored(raw: str | None) -> object:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _object(raw: str | None) -> Object:
    value = _stored(raw)
    return value if isinstance(value, dict) else {}


def _strings(value: Object, *keys: str) -> Object:
    return {key: value[key] for key in keys if isinstance(value.get(key), str) and value[key]}


def _owner_session(store: Store, principal: Principal, session_id: str) -> Row:
    row = store.row(
        "SELECT * FROM sessions WHERE id = ? AND owner = ?", session_id, principal.endpoint_id
    )
    if principal.kind != "human" or row is None:
        raise missing()
    store.access(principal, row["conversation"])
    return row


def _visible_item(store: Store, principal: Principal, delivery: Row, item: Row) -> bool:
    if item["message"] is None:
        return False
    try:
        message = store.message_row(principal, item["message"])
        member = store.access(principal, message["conversation"])
    except WireError:
        return False
    if item["request"] is not None and item["request"] != item["request_id"]:
        return False
    if principal.endpoint_id == message["sender"]:
        return item["requester_epoch"] in (None, member["epoch"])
    if principal.endpoint_id != delivery["recipient"]:
        return False
    epoch = item["recipient_epoch"] if item["recipient_epoch"] is not None else item["epoch"]
    return bool(epoch == member["epoch"])


def _items(store: Store, delivery: Row) -> list[Row]:
    return store.rows(
        _ITEM_AUTHORITY + " ORDER BY i.ordinal", delivery["recipient"], delivery["id"]
    )


def _state_fields(row: Row) -> Object:
    state = row["state"]
    if state == "held" and row["held_reason"] not in _HELD_REASONS:
        state = "pending"
    result = dict(state=state if state in transitions("delivery")["states"] else "pending")
    if result["state"] == "held":
        result["heldReason"] = row["held_reason"]
    if _known_reason(row["failure"]):
        result["failure"] = row["failure"]
    elif state == "failed":
        result["failure"] = "unsupported"
    return result


def _usage(figures: object, source: object, scope: object) -> Object:
    if not isinstance(figures, dict) or not isinstance(source, str) or not source:
        return {}
    if scope not in ("turn", "snapshot", "cumulative"):
        return {}
    tokens = {}
    for key in (
        "inputTokens",
        "outputTokens",
        "cacheReadTokens",
        "cacheWriteTokens",
        "contextTokens",
    ):
        count = figures.get(key)
        tokens[key] = count if type(count) is int and 0 <= count <= MAX_INTEGER else None
    cost = figures.get("costUsd")
    if (
        not isinstance(cost, (int, float))
        or isinstance(cost, bool)
        or not 0 <= cost <= MAX_INTEGER
        or not math.isfinite(cost)
    ):
        cost = None
    return dict(figures=dict(costUsd=cost, **tokens), source=source, scope=scope)


_SWITCHES = {"turn.stop", "permissions.routed", "model.choice", "guide.plan"}
_CHOICES = {
    "turn.events": ("text", "activity"),
    "profile.choice": ("neutral", "personal"),
    "evidence": ("delivered", "read", "usage"),
}
_VALUES = {
    "deliver.wake": ("listening", "idle", "closed"),
    "native.open": ("none", "handoff", "resident"),
    "presence": ("exact", "inferred"),
}


def _capabilities(store: Store, row: Row) -> Object:
    values: Object = {}
    assumed: list[str] = []
    failed: list[Object] = []
    result = dict(v=1, values=values, assumed=assumed, failed=failed)
    if not row["tool_version"] or not row["driver_version"]:
        return result
    matches = store.rows(
        """SELECT capability, result, detail FROM capability_proofs
           WHERE connector = ? AND adapter = ? AND tool_version = ? AND driver_version = ?""",
        row["connector"],
        row["adapter"],
        row["tool_version"],
        row["driver_version"],
    )
    proofs = {proof["capability"]: proof for proof in matches}
    declared = _object(row["declared_capabilities"])
    for key in sorted(declared.keys() & (_SWITCHES | _CHOICES.keys() | _VALUES.keys())):
        value = declared[key]
        if key in _CHOICES and isinstance(value, list):
            value = [option for option in _CHOICES[key] if option in value]
        if not (
            key in _SWITCHES
            and type(value) is bool
            or key in _CHOICES
            and isinstance(value, list)
            or key in _VALUES
            and value in _VALUES[key]
        ):
            continue
        proof = proofs.get(key)
        if proof is not None and proof["result"] == "failed":
            reason = proof["detail"] if _known_reason(proof["detail"]) else "unsupported"
            failed.append(dict(key=key, reason=reason))
        elif proof is not None or row["check_passed"]:
            values[key] = value
            if proof is None and value:
                assumed.append(key)
    return result


def _session_view(store: Store, principal: Principal, row: Row) -> Object:
    state = row["state"] if row["state"] in transitions("session")["states"] else "blocked"
    value = dict(
        id=row["id"],
        connector=row["connector"],
        adapter=row["adapter"],
        kind=row["kind"],
        endpointId=row["endpoint"],
        conversation=row["conversation"],
        name=row["name"],
        folder=row["folder"],
        profile=row["profile"],
        permissions=row["permissions"],
        state=state,
        stateAt=row["state_at"],
        createdAt=row["created"],
        ownerEndpointId=row["owner"],
        capabilities=_capabilities(store, row),
    )
    for key, column in (
        ("nativeId", "native_id"),
        ("modelRequested", "model_requested"),
        ("modelReported", "model_reported"),
        ("brief", "brief"),
        ("detail", "detail"),
        ("lastActiveAt", "last_active_at"),
        ("toolVersion", "tool_version"),
    ):
        if row[column] is not None:
            value[key] = row[column]
    if _known_reason(row["reason"]):
        value["reason"] = row["reason"]
    elif state == "blocked":
        value["reason"] = "unsupported"
    folders = _stored(row["extra_folders"])
    if isinstance(folders, list):
        value["extraFolders"] = [item for item in folders if isinstance(item, str) and item]
    value["ruleCount"] = len(_rule_views(store, row["id"]))
    raw_usage = _object(row["usage"])
    usage = _usage(raw_usage.get("figures"), raw_usage.get("source"), raw_usage.get("scope"))
    if not usage:
        for delivery in store.rows(
            _DELIVERY_ROWS
            + """
            WHERE d.session = ? AND d.usage IS NOT NULL
            ORDER BY d.created DESC, d.id DESC
            """,
            row["id"],
        ):
            items = _items(store, delivery)
            if items and all(_visible_item(store, principal, delivery, item) for item in items):
                usage = _usage(
                    _stored(delivery["usage"]), delivery["usage_source"], delivery["usage_scope"]
                )
                if usage:
                    break
    if usage:
        value["usage"] = usage
    open_deliveries: list[Object] = []
    records = store.rows(
        _DELIVERY_ROWS
        + """
        WHERE d.session = ? AND d.state NOT IN ('answered', 'declined', 'resolved', 'cancelled')
          AND (d.state NOT IN ('failed', 'expired')
               OR NOT EXISTS (SELECT 1 FROM deliveries AS r WHERE r.retry_of = d.id))
        ORDER BY d.created DESC, d.id DESC
        """,
        row["id"],
    )
    for delivery in records:
        items = _items(store, delivery)
        visible = [item for item in items if _visible_item(store, principal, delivery, item)]
        if not visible:
            continue
        if len(open_deliveries) < 10:
            open_deliveries.append(
                dict(
                    deliveryId=delivery["id"],
                    messageId=visible[0]["message"],
                    **_state_fields(delivery),
                )
            )
        if (
            delivery["id"] == row["active_delivery"]
            and delivery["state"] in {"delivered", "read"}
            and delivery["started"]
            and visible == items
        ):
            value["current"] = dict(deliveryId=delivery["id"], startedAt=delivery["started"])
    value["open"] = open_deliveries
    return value


def sessions(store: Store, principal: Principal) -> Object:
    if principal.kind != "human":
        return dict(sessions=[])
    rows = store.rows(
        "SELECT * FROM sessions WHERE owner = ? ORDER BY created, id", principal.endpoint_id
    )
    views = []
    for row in rows:
        try:
            store.access(principal, row["conversation"])
        except WireError:
            continue
        views.append(_session_view(store, principal, row))
    return dict(sessions=views)


def session(store: Store, principal: Principal, session_id: str) -> Object:
    return _session_view(store, principal, _owner_session(store, principal, session_id))


def deliveries(store: Store, principal: Principal, message_id: str) -> Object:
    message = store.message_row(principal, message_id)
    rows = store.rows(
        _DELIVERY_ROWS
        + """
        WHERE (s.endpoint = ? OR ? = ?)
          AND EXISTS (SELECT 1 FROM delivery_items AS i WHERE i.delivery = d.id AND i.message = ?)
        ORDER BY d.created, d.id
        """,
        principal.endpoint_id,
        principal.endpoint_id,
        message["sender"],
        message_id,
    )
    projected = []
    for row in rows:
        items = _items(store, row)
        ordinals = {
            item["ordinal"]
            for item in items
            if item["message"] == message_id and _visible_item(store, principal, row, item)
        }
        if not ordinals:
            continue
        whole_delivery = len(ordinals) == len(items)
        if whole_delivery:
            ordinals.add(0)
        facts = store.rows(
            "SELECT ordinal, fact, at, attester FROM delivery_facts WHERE delivery = ? "
            "ORDER BY at, ordinal, fact",
            row["id"],
        )
        value = dict(
            id=row["id"],
            sessionId=row["session"],
            recipientEndpointId=row["recipient"],
            attempt=row["attempt"],
            **_state_fields(row),
            facts=[
                dict(fact)
                for fact in facts
                if fact["ordinal"] in ordinals and fact["fact"] in transitions("delivery")["states"]
            ],
        )
        if row["outcome_message"] and whole_delivery:
            try:
                outcome = store.message_row(principal, row["outcome_message"])
            except WireError:
                pass
            else:
                if outcome["conversation"] == message["conversation"]:
                    value["outcomeMessageId"] = outcome["id"]
        projected.append(value)
    if not projected and principal.endpoint_id != message["sender"]:
        member = store.access(principal, message["conversation"])
        if (
            store.rooms.request_for_delivery(principal.endpoint_id, message["id"], member["epoch"])
            is None
        ):
            raise missing()
    return dict(deliveries=projected)


def _public_event(row: Row) -> Object | None:
    kind = row["kind"]
    if kind not in {"text", "activity"}:
        return None
    payload = _object(row["payload"])
    if kind == "text":
        value = _strings(payload, "block")
        if not value:
            return None
    else:
        value = _strings(payload, "id", "status", "origin")
        if (
            len(value) != 3
            or not IDENTIFIER.fullmatch(value["id"])
            or value["status"] not in {"started", "completed", "failed", "denied"}
            or value["origin"] not in {"external", "service"}
        ):
            return None
        # Native titles and detail may contain command arguments or local paths.
        tool_kind = payload.get("kind")
        if not isinstance(tool_kind, str) or tool_kind not in _ACTIVITY_TITLES:
            tool_kind = "other"
        value.update(kind=tool_kind, title=_ACTIVITY_TITLES.get(tool_kind, "Tool activity"))
        effect = payload.get("verifiedEffect")
        if isinstance(effect, dict) and _strings(effect, "summary"):
            value["verifiedEffect"] = {"summary": "The service verified a side effect."}
    return dict(
        deliveryId=row["delivery"], seq=row["seq"], at=row["at"], kind=kind, **{kind: value}
    )


def activity(store: Store, principal: Principal, delivery_id: str, after: int) -> Object:
    row = store.row(_DELIVERY_ROWS + " WHERE d.id = ?", delivery_id)
    if row is None:
        raise missing()
    items = _items(store, row)
    if not items or not all(_visible_item(store, principal, row, item) for item in items):
        raise missing()
    scanned = store.database.execute(
        """SELECT delivery, seq, at, kind, payload FROM turn_events
           WHERE delivery = ? AND seq > ? AND kind IN ('text', 'activity') ORDER BY seq""",
        (delivery_id, after),
    )
    events: list[Object] = []
    for item in scanned:
        event = _public_event(item)
        if event is not None:
            if len(events) == _ACTIVITY_PAGE_SIZE:
                return dict(events=events, done=False)
            events.append(event)
    return dict(events=events, done=row["state"] in terminal_deliveries())


def _rule(value: Object) -> Object:
    kind = value.get("kind")
    if kind == "command":
        fields = _strings(value, "command", "cwd")
    elif kind == "edit":
        fields = _strings(value, "folder")
    else:
        return {}
    if len(fields) != (2 if kind == "command" else 1):
        return {}
    return dict(kind=kind, **fields)


def permission_requests(store: Store, principal: Principal) -> Object:
    if principal.kind != "human":
        return dict(requests=[])
    rows = store.rows(
        """SELECT p.*, t.conversation, s.conversation AS session_conversation
           FROM permission_requests AS p
           JOIN sessions AS s ON s.id = p.session
           JOIN delivery_items AS i ON i.delivery = p.delivery AND i.ordinal = 1
           JOIN messages AS m ON m.id = i.message JOIN topics AS t ON t.id = m.topic
           WHERE s.owner = ? AND p.state = 'pending' AND s.active_delivery = p.delivery
             AND NOT EXISTS (SELECT 1 FROM turn_events AS e
                             WHERE e.delivery = p.delivery AND e.kind = 'ended')
           ORDER BY p.created, p.id""",
        principal.endpoint_id,
    )
    requests = []
    now = timestamp(utc_now().replace("Z", "+00:00"))
    for row in rows:
        try:
            store.access(principal, row["session_conversation"])
            store.access(principal, row["conversation"])
            if timestamp(row["expires"].replace("Z", "+00:00")) <= now:
                continue
        except (WireError, ValueError):
            continue
        requests.append(permission_request_view(row))
    return dict(requests=requests)


def permission_request_view(row: Row) -> Object:
    """Project a permission row already scoped to its owner and conversation."""
    inputs = _object(row["input"])
    action_fields = inputs.get("action")
    action = action_fields.get("kind") if isinstance(action_fields, dict) else None
    if action not in ("command", "edit", "other"):
        action = "other"
    detail = inputs.get("detail")
    detail = _strings(detail, "command", "path", "cwd") if isinstance(detail, dict) else {}
    request = dict(
        id=row["id"],
        sessionId=row["session"],
        deliveryId=row["delivery"],
        conversationId=row["conversation"],
        toolCallId=row["tool_call"],
        tool=row["tool"],
        summary=row["summary"],
        action=dict(kind=action),
        detail=detail,
        state=row["state"],
        createdAt=row["created"],
        expiresAt=row["expires"],
    )
    suggestion = _rule(_object(row["suggested_rule"]))
    if suggestion.get("kind") == action:
        request["suggestedRule"] = suggestion
    return request


def rules(store: Store, principal: Principal, session_id: str) -> Object:
    _owner_session(store, principal, session_id)
    return dict(rules=_rule_views(store, session_id))


def _rule_views(store: Store, session_id: str) -> list[Object]:
    rows = store.rows(
        "SELECT * FROM permission_rules WHERE session = ? ORDER BY created, id", session_id
    )
    projected = []
    for row in rows:
        match = _rule(_object(row["match"]))
        if match:
            projected.append(
                dict(
                    id=row["id"],
                    sessionId=session_id,
                    tool=row["tool"],
                    match=match,
                    createdAt=row["created"],
                    fromRequestId=row["from_request"],
                )
            )
    return projected
