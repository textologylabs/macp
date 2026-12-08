"""Route v3 requests to authorised workspace operations."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

from macpd import registry
from macpd.ledger import views
from macpd.receipts import find_holds, hold
from macpd.store.kernel import Object, Principal, Store
from macpd.store.wire import (
    CAPABILITIES,
    WIRE_VERSIONS,
    WireError,
    identifier,
    invalid,
    missing,
    number,
    unsupported,
)

from .validation import body

if TYPE_CHECKING:
    from macpd.sessions.runtime import SessionRuntime

_HIERARCHY = re.compile(r"/v3/conversations/(room|direct)/([^/]+)/topics/([^/]+)/messages")
_SEEN = re.compile(r"/v3/messages/([^/]+)/seen-receipts")
_SOURCE = re.compile(r"/v3/messages/([^/]+)/source")
_MESSAGE = re.compile(r"/v3/messages/([^/]+)")
_ROOM = re.compile(r"/v3/rooms/([^/]+)")
_COORDINATION = re.compile(r"/v3/rooms/([^/]+)/coordination")
_ROOM_ACTION = re.compile(r"/v3/rooms/([^/]+)/actions")
_REQUEST_ACTION = re.compile(r"/v3/requests/([^/]+)/actions")
_CONNECTOR_NOTICE = re.compile(r"/v3/connectors/([^/]+)/notice")
_SESSION = re.compile(r"/v3/sessions/([^/]+)")
_SESSION_ACTION = re.compile(r"/v3/sessions/([^/]+)/actions")
_RETRY_DELIVERY = re.compile(r"/v3/deliveries/([^/]+)/retry")
_DECIDE_PERMISSION = re.compile(r"/v3/permission-requests/([^/]+)/decision")
_PERMISSION_RULE = re.compile(r"/v3/permission-rules/([^/]+)")
_RULES = re.compile(r"/v3/sessions/([^/]+)/rules")
_DELIVERIES = re.compile(r"/v3/messages/([^/]+)/deliveries")
_ACTIVITY = re.compile(r"/v3/deliveries/([^/]+)/activity")
_AGENT_SESSIONS = "agent-sessions"
_AGENT_WIRE_VERSIONS = [{"major": 3, "minMinor": 0, "maxMinor": 1}]
_REVISION = re.compile(r"/v3/resources/(room|topic|message)/([^/]+)/revision")


@dataclass(frozen=True)
class EventStream:
    consumer_id: str
    after: int | None


def negotiate(raw: bytes) -> tuple[int, frozenset[str]]:
    offer = body("session-request", raw)
    ranges = offer["supported"]
    if len({item["major"] for item in ranges}) != len(ranges) or any(
        item["minMinor"] > item["maxMinor"] for item in ranges
    ):
        raise invalid()
    offered = frozenset(offer["capabilities"])
    features = offered & CAPABILITIES
    agent_sessions = _AGENT_SESSIONS in offered
    v3 = next((item for item in ranges if item["major"] == 3), None)
    if agent_sessions and v3 and v3["minMinor"] <= 1 <= v3["maxMinor"]:
        return 1, features | {_AGENT_SESSIONS}
    if v3 is None or v3["minMinor"] != 0:
        raise WireError(
            426,
            "incompatible_version",
            "There is no common wire version.",
            supported=_AGENT_WIRE_VERSIONS if agent_sessions else WIRE_VERSIONS,
            repair=(
                "Use a client that supports MACP 3.0 or 3.1."
                if agent_sessions
                else "Use a client that supports MACP 3.0."
            ),
        )
    return 0, features


def is_session_offer(raw: bytes) -> bool:
    """Select the reserved legacy offer path before applying its strict schema."""
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return False
    return isinstance(value, dict) and "supported" in value


def is_session_start(raw: bytes) -> bool:
    try:
        body("session-start", raw)
    except WireError:
        return False
    return True


def session_write_allows_empty(method: str, target: str) -> bool:
    return method == "POST" and _RETRY_DELIVERY.fullmatch(urlsplit(target).path) is not None


def session_write_route(
    runtime: SessionRuntime,
    capabilities: frozenset[str],
    method: str,
    target: str,
    raw: bytes,
    *,
    authorize: Callable[[], Principal],
) -> tuple[int, Object] | None:
    from . import session_routes

    uri = urlsplit(target)
    path = uri.path
    if method == "POST" and path == "/v3/sessions":
        _feature(capabilities, _AGENT_SESSIONS)
        _query(uri.query)
        value = body("session-start", raw)
        return runtime.call(
            lambda manager: session_routes.start(
                manager,
                authorize,
                value,
                providers=runtime.providers,
                connectors=runtime.connectors,
            )
        )
    if method == "PATCH" and (match := _SESSION.fullmatch(path)):
        _feature(capabilities, _AGENT_SESSIONS)
        _query(uri.query)
        session_id, value = identifier(match[1]), body("session-patch", raw)
        return 200, runtime.call(
            lambda manager: session_routes.patch(manager, authorize, session_id, value)
        )
    if method == "POST" and (match := _SESSION_ACTION.fullmatch(path)):
        _feature(capabilities, _AGENT_SESSIONS)
        _query(uri.query)
        session_id, value = identifier(match[1]), body("session-action", raw)
        return 200, runtime.call(
            lambda manager: session_routes.action(manager, authorize, session_id, value)
        )
    if method == "POST" and (match := _RETRY_DELIVERY.fullmatch(path)):
        _feature(capabilities, _AGENT_SESSIONS)
        _query(uri.query)
        _empty(raw)
        delivery_id = identifier(match[1])
        return 201, runtime.call(
            lambda manager: session_routes.retry(manager, authorize, delivery_id)
        )
    if method == "POST" and (match := _DECIDE_PERMISSION.fullmatch(path)):
        _feature(capabilities, _AGENT_SESSIONS)
        _query(uri.query)
        card_id, value = identifier(match[1]), body("permission-decision", raw)
        return 200, runtime.call(
            lambda manager: session_routes.decide(manager, authorize, card_id, value)
        )
    if method == "DELETE" and (match := _PERMISSION_RULE.fullmatch(path)):
        _feature(capabilities, _AGENT_SESSIONS)
        _query(uri.query)
        _empty(raw)
        rule_id = identifier(match[1])
        return 200, runtime.call(
            lambda manager: session_routes.revoke_rule(manager, authorize, rule_id)
        )
    return None


def _empty(raw: bytes) -> None:
    if raw:
        body("empty", raw)


def _query(raw: str, *keys: str, required: str | None = None) -> dict[str, str]:
    try:
        # Python 3.10 rejects an empty query under strict parsing; 3.11 and later accept it.
        pairs = (
            parse_qsl(
                raw, strict_parsing=True, keep_blank_values=True, encoding="utf-8", errors="strict"
            )
            if raw
            else []
        )
    except ValueError as error:
        raise invalid() from error
    result = dict(pairs)
    if (
        len(pairs) != len(result)
        or result.keys() - set(keys)
        or (required is not None and required not in result)
    ):
        raise invalid()
    return result


def _optional(query: dict[str, str], key: str) -> int | None:
    return number(query[key]) if key in query else None


def _limit(query: dict[str, str]) -> int:
    return number(query.get("limit", "50"), minimum=1, maximum=100)


def _feature(capabilities: frozenset[str], required: str) -> None:
    if required not in capabilities:
        raise unsupported()


def route(
    store: Store,
    principal: Principal,
    capabilities: frozenset[str],
    method: str,
    target: str,
    raw: bytes,
    last_event: str | None,
    *,
    runtime: SessionRuntime | None = None,
) -> tuple[int, Object] | EventStream:
    uri = urlsplit(target)
    path, query = uri.path, uri.query
    packages = None if runtime is None else runtime.providers
    if method == "GET":
        if path == "/v3/connectors":
            _feature(capabilities, _AGENT_SESSIONS)
            _query(query)
            connectors = None if runtime is None else runtime.connectors
            return 200, registry.listing(store, principal, packages=packages, connectors=connectors)
        if path == "/v3/sessions":
            _feature(capabilities, _AGENT_SESSIONS)
            _query(query)
            return 200, views.sessions(store, principal)
        if match := _SESSION.fullmatch(path):
            _feature(capabilities, _AGENT_SESSIONS)
            _query(query)
            return 200, views.session(store, principal, identifier(match[1]))
        if match := _DELIVERIES.fullmatch(path):
            _feature(capabilities, _AGENT_SESSIONS)
            _query(query)
            return 200, views.deliveries(store, principal, identifier(match[1]))
        if match := _ACTIVITY.fullmatch(path):
            _feature(capabilities, _AGENT_SESSIONS)
            activity_after = number(_query(query, "after").get("after", "0"))
            return 200, views.activity(store, principal, identifier(match[1]), activity_after)
        if path == "/v3/permission-requests":
            _feature(capabilities, _AGENT_SESSIONS)
            if _query(query, "state", required="state")["state"] != "pending":
                raise invalid()
            return 200, views.permission_requests(store, principal)
        if match := _RULES.fullmatch(path):
            _feature(capabilities, _AGENT_SESSIONS)
            _query(query)
            return 200, views.rules(store, principal, identifier(match[1]))
    if method == "GET" and path == "/v3/action-holds":
        _feature(capabilities, "seen-receipts")
        params = _query(query, "messageId", required="messageId")
        return 200, find_holds(store, principal, identifier(params["messageId"]))
    if match := re.fullmatch(r"/v3/action-holds/([^/]+)/([^/]+)(?:/(claim|cancel|approve))?", path):
        _feature(capabilities, "seen-receipts")
        if query:
            raise invalid()
        owner, action = identifier(match[1]), identifier(match[2])
        if method == "GET" and not match[3]:
            return 200, hold(store, principal, owner, action, "read", {})
        if method == "POST":
            operation = match[3] or "create"
            if match[3] and raw not in (b"", b"{}"):
                raise invalid()
            value = {} if match[3] else body("action-hold", raw)
            return 200, hold(store, principal, owner, action, operation, value)
        raise missing()
    if method == "GET" and path == "/v3/inbox":
        params = _query(query, "consumerId", "after", "limit", required="consumerId")
        return 200, store.inbox(
            principal,
            identifier(params["consumerId"]),
            _optional(params, "after"),
            _limit(params),
        )
    if method == "GET" and path == "/v3/events":
        _feature(capabilities, "events")
        params = _query(query, "consumerId", "after", required="consumerId")
        consumer = identifier(params["consumerId"])
        store.consumer(principal, consumer)
        after = _optional(params, "after")
        if last_event is not None:
            header = number(last_event)
            if after is not None and after != header:
                raise invalid()
            after = header
        return EventStream(consumer, after)
    if method == "GET" and (match := _HIERARCHY.fullmatch(path)):
        kind, conversation, topic = match.groups()
        params = _query(query, "after", "through", "limit")
        dest = dict(kind=kind, conversationId=identifier(conversation), topicId=identifier(topic))
        return 200, store.history(
            principal,
            dest,
            number(params.get("after", "0")),
            _optional(params, "through"),
            _limit(params),
        )
    if method == "GET" and (match := _SEEN.fullmatch(path)):
        _feature(capabilities, "seen-receipts")
        params = _query(query, "revision", "after", "limit", required="revision")
        seen_after = params.get("after")
        return 200, store.seen_page(
            principal,
            identifier(match[1]),
            number(params["revision"], minimum=1),
            identifier(seen_after) if seen_after is not None else None,
            _limit(params),
        )
    if method == "GET" and (match := _SOURCE.fullmatch(path)):
        params = _query(query, "sourceId", "revision", required="sourceId")
        if "revision" not in params:
            raise invalid()
        return 200, store.external_preview(
            principal,
            identifier(match[1]),
            identifier(params["sourceId"]),
            identifier(params["revision"]),
        )
    if query:
        raise invalid()
    if method == "POST" and (match := _CONNECTOR_NOTICE.fullmatch(path)):
        _feature(capabilities, _AGENT_SESSIONS)
        if raw.strip(b" \t\r\n") not in (b"", b"{}"):
            raise invalid()
        return 200, registry.acknowledge(store, principal, identifier(match[1]), packages=packages)
    if method == "POST" and path == "/v3/messages":
        return store.post(principal, body("message-post", raw), capabilities)
    if method == "POST" and path == "/v3/inbox/receipts":
        receipt: dict[str, Any] = body("delivery-receipt-request", raw)
        return 200, store.delivery_receipt(principal, receipt["consumerId"], receipt["through"])
    if method == "POST" and path == "/v3/seen-receipts":
        _feature(capabilities, "seen-receipts")
        return 200, store.record_seen(principal, body("seen-receipt-request", raw))
    if method == "GET" and (match := _MESSAGE.fullmatch(path)):
        return 200, store.present(principal, store.message_row(principal, identifier(match[1])))
    if method == "GET" and (match := _REVISION.fullmatch(path)):
        return 200, store.revision(principal, match[1], identifier(match[2]))
    if method == "GET" and path == "/v3/requests":
        return 200, store.rooms.personal_requests(principal)
    if method == "POST" and (match := _REQUEST_ACTION.fullmatch(path)):
        return 200, store.rooms.personal_action(
            principal, identifier(match[1]), body("request-action", raw)
        )
    if method == "GET" and (match := _COORDINATION.fullmatch(path)):
        return 200, store.rooms.snapshot(principal, identifier(match[1]))
    if method == "POST" and (match := _ROOM_ACTION.fullmatch(path)):
        return 200, store.rooms.action(principal, identifier(match[1]), body("room-action", raw))
    if match := _ROOM.fullmatch(path):
        room = identifier(match[1])
        if method == "GET":
            return 200, store.room(principal, room)
        if method == "PATCH":
            return 200, store.patch_room(principal, room, body("room-patch", raw))
    raise missing()
