"""Conversions between process protocol JSON and the SessionAdapter shapes.

The protocol carries the SessionAdapter verbs and events in camelCase. Malformed
input raises ValueError, KeyError or TypeError, which the server answers as
invalid params.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from macpd.sessions.adapter import (
    AdapterEvent,
    Check,
    Delivery,
    OpenDelivery,
    PermissionDecision,
    Session,
    SessionSpec,
    SessionState,
    StdioServer,
    valid_level,
)

Object = dict[str, Any]

_PROFILES = ("neutral", "personal", "own")
_KINDS = ("managed", "attached")
_STATES = (
    "pairing",
    "ready",
    "working",
    "waiting-permission",
    "away",
    "closed",
    "blocked",
    "stopped",
    "lost",
)
_EVENT_KEYS = {
    "delivery_id": "deliveryId",
    "tool_kind": "toolKind",
    "tool_call_id": "toolCallId",
    "tool_input": "toolInput",
    "expires_at": "expiresAt",
    "stop_reason": "stopReason",
}
_FIGURES = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_read_tokens": "cacheReadTokens",
    "cache_write_tokens": "cacheWriteTokens",
    "context_tokens": "contextTokens",
    "cost_usd": "costUsd",
}


def timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _object(value: object) -> Object:
    if not isinstance(value, dict):
        raise TypeError("Expected an object")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("Expected a string")
    return value


def _optional(value: object) -> str | None:
    return None if value is None else _text(value)


def _choice(value: object, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ValueError("Unexpected value")
    return str(value)


def _level(value: object) -> str:
    if not valid_level(value):
        raise ValueError("Unexpected value")
    return str(value)


def _datetime(value: object) -> datetime:
    text = _text(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("Expected an aware timestamp")
    return parsed


def spec_from_wire(value: object) -> SessionSpec:
    spec = _object(value)
    return {
        "id": _text(spec["id"]),
        "name": _text(spec["name"]),
        "folder": Path(_text(spec["folder"])),
        "profile": cast(Any, _choice(spec["profile"], _PROFILES)),
        "permissions": _level(spec["permissions"]),
        "model": _optional(spec["model"]),
        "brief": _optional(spec["brief"]),
        "conversation": _optional(spec["conversation"]),
    }


def session_from_wire(value: object) -> Session:
    session = _object(value)
    completed = session["hasCompletedTurn"]
    if not isinstance(completed, bool):
        raise TypeError("Expected a boolean")
    return {
        "spec": spec_from_wire(session["spec"]),
        "kind": cast(Any, _choice(session["kind"], _KINDS)),
        "native_id": _text(session["nativeId"]),
        "state": cast(SessionState, _choice(session["state"], _STATES)),
        "tool_version": _optional(session["toolVersion"]),
        "has_completed_turn": completed,
    }


def delivery_from_wire(value: object) -> Delivery:
    delivery = _object(value)
    return {
        "id": _text(delivery["id"]),
        "frame": _object(delivery["frame"]),
        "prompt": _text(delivery["prompt"]),
        "expires_at": _datetime(delivery["expiresAt"]),
    }


def open_deliveries_from_wire(value: object) -> list[OpenDelivery]:
    if not isinstance(value, list):
        raise TypeError("Expected a list")
    result: list[OpenDelivery] = []
    for item in value:
        entry = _object(item)
        sequence = entry["lastSequence"]
        if type(sequence) is not int or sequence < 0:
            raise ValueError("Expected a sequence number")
        result.append(
            {"delivery": delivery_from_wire(entry["delivery"]), "last_sequence": sequence}
        )
    return result


def agent_ops_from_wire(value: object) -> StdioServer:
    server = _object(value)
    command = Path(_text(server["command"]))
    if not command.is_absolute():
        raise ValueError("The agent-operations command must be absolute")
    args = server["args"]
    if not isinstance(args, list):
        raise TypeError("Expected a list")
    env = _object(server["env"])
    return {
        "name": _text(server["name"]),
        "command": command,
        "args": [_text(arg) for arg in args],
        "env": {_text(name): _text(item) for name, item in env.items()},
    }


def decision_from_wire(value: object) -> PermissionDecision | None:
    if value is None:
        return None
    entry = _object(value)
    decision: PermissionDecision = {
        "decision": cast(Any, _choice(entry["decision"], ("allow", "deny")))
    }
    if "remember" in entry:
        if not isinstance(entry["remember"], bool):
            raise TypeError("Expected a boolean")
        decision["remember"] = entry["remember"]
    if "message" in entry:
        decision["message"] = _text(entry["message"])
    return decision


def check_to_wire(check: Check) -> Object:
    return {
        "state": check["state"],
        "toolVersion": check["tool_version"],
        "login": check["login"],
        "missing": list(check["missing"]),
        "reason": check["reason"],
        "detail": check["detail"],
    }


def event_to_wire(event: AdapterEvent) -> Object:
    """Convert top-level event members. Nested detail and tool input pass unchanged."""
    wire: Object = {}
    for key, value in event.items():
        if key == "settle":
            continue
        if key == "figures":
            figures = cast(Mapping[str, object], value)
            value = {_FIGURES[name]: item for name, item in figures.items()}
        elif isinstance(value, datetime):
            value = timestamp(value)
        elif isinstance(value, Mapping):
            value = dict(value)
        wire[_EVENT_KEYS.get(key, key)] = value
    return wire
