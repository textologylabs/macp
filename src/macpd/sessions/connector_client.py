"""Serve the session adapter through the Sessions interface of a connector program.

The manager keeps its adapter contract. Each verb becomes a session/* request to
the connector chosen for the session, with the snake_case adapter shapes mapped
to and from the camelCase process wire shapes of the contracts/v3 README.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from typing import Any, cast, get_args

from macpd.ledger import timestamp
from macpd.process import (
    ConnectorRef,
    MethodNotFound,
    ProcessHost,
    Program,
    ProgramError,
    ProtocolViolation,
    wire_spec,
)
from macpd.store.wire import WireError

from .adapter import (
    AdapterEvent,
    Check,
    Delivery,
    EventSink,
    Host,
    Liveness,
    OpenDelivery,
    Opened,
    PermissionDecision,
    ReasonCode,
    Recovered,
    Session,
    SessionSpec,
    SettlePermission,
)

Object = dict[str, Any]

_OPAQUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SESSION_ID = re.compile(r"ses_[0-9a-f]{32}")
_MAX_SAFE = 2**53 - 1
_REASONS: frozenset[str] = frozenset(get_args(ReasonCode))
_FIGURES = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cacheReadTokens": "cache_read_tokens",
    "cacheWriteTokens": "cache_write_tokens",
    "contextTokens": "context_tokens",
}
_ACTION_DETAIL = {"command": 65536, "path": 4096, "cwd": 4096}


class _Invalid(Exception):
    """A wire value does not match the process contract."""


def _text(value: object, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise _Invalid
    return value


def _optional_text(value: object, maximum: int) -> str | None:
    return None if value is None else _text(value, maximum)


def _opaque(value: object) -> str:
    if not isinstance(value, str) or not _OPAQUE.fullmatch(value):
        raise _Invalid
    return value


def _choice(value: object, choices: Collection[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise _Invalid
    return value


def _count(value: object, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= _MAX_SAFE:
        raise _Invalid
    return value


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise _Invalid
    try:
        return timestamp(value)
    except WireError:
        raise _Invalid from None


def _object(value: object) -> Object:
    if not isinstance(value, dict):
        raise _Invalid
    return value


def _figure(value: object) -> int | None:
    return None if value is None else _count(value, 0)


def _cost(value: object) -> float | None:
    if value is None:
        return None
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not isfinite(value)
        or value < 0
    ):
        raise _Invalid
    return float(value)


def _wire_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _wire_session(session: Session) -> Object:
    return {
        "spec": wire_spec(session["spec"]),
        "kind": session["kind"],
        "nativeId": session["native_id"],
        "state": session["state"],
        "toolVersion": session["tool_version"],
        "hasCompletedTurn": session["has_completed_turn"],
    }


def _wire_delivery(delivery: Delivery) -> Object:
    return {
        "id": delivery["id"],
        "frame": dict(delivery["frame"]),
        "prompt": delivery["prompt"],
        "expiresAt": _wire_time(delivery["expires_at"]),
    }


def _activity(raw: Object, event: Object) -> None:
    event["id"] = _opaque(raw.get("id"))
    event["origin"] = _choice(raw.get("origin"), ("external", "service"))
    if "toolKind" in raw:
        event["tool_kind"] = _text(raw["toolKind"], 128)
    if "title" in raw:
        event["title"] = _text(raw["title"], 1024)
    if "detail" in raw:
        event["detail"] = _object(raw["detail"])
    if "status" in raw:
        event["status"] = _choice(raw["status"], ("started", "completed", "failed", "denied"))


def _permission(raw: Object, event: Object) -> None:
    event["id"] = _opaque(raw.get("id"))
    event["tool"] = _text(raw.get("tool"), 256)
    event["summary"] = _text(raw.get("summary"), 2048)
    event["action"] = _choice(raw.get("action"), ("command", "edit", "other"))
    detail = _object(raw.get("detail"))
    event["detail"] = {
        key: _text(detail[key], maximum) for key, maximum in _ACTION_DETAIL.items() if key in detail
    }
    event["expires_at"] = _time(raw.get("expiresAt"))
    if "toolCallId" in raw:
        event["tool_call_id"] = _opaque(raw["toolCallId"])
    if "toolInput" in raw:
        event["tool_input"] = _object(raw["toolInput"])


def _usage(raw: Object, event: Object) -> None:
    figures = _object(raw.get("figures"))
    if not {*_FIGURES, "costUsd"} <= figures.keys():
        raise _Invalid
    decoded: dict[str, object] = {name: _figure(figures[key]) for key, name in _FIGURES.items()}
    decoded["cost_usd"] = _cost(figures["costUsd"])
    event["figures"] = decoded
    event["source"] = _text(raw.get("source"), 256)
    event["scope"] = _choice(raw.get("scope"), ("turn", "snapshot", "cumulative"))


def _ended(raw: Object, event: Object) -> None:
    event["outcome"] = _choice(raw.get("outcome"), ("completed", "failed", "interrupted"))
    if "reason" in raw:
        event["reason"] = _choice(raw["reason"], _REASONS)
    if "stopReason" in raw:
        event["stop_reason"] = _text(raw["stopReason"], 256)


def decode_event(params: Mapping[str, Any]) -> tuple[str, AdapterEvent]:
    """Decode session/event params. Permission events still need their settle callable.

    Raises ProtocolViolation when the notification does not match the contract.
    """
    try:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise _Invalid
        raw = _object(params.get("event"))
        kind = raw.get("kind")
        event: Object = {
            "delivery_id": _opaque(raw.get("deliveryId")),
            "seq": _count(raw.get("seq"), 1),
            "at": _time(raw.get("at")),
            "kind": kind,
        }
        if kind == "accepted":
            if "evidence" in raw:
                event["evidence"] = _choice(raw["evidence"], ("delivered", "read"))
        elif kind == "text":
            event["block"] = _text(raw.get("block"), 1048576)
        elif kind == "activity":
            _activity(raw, event)
        elif kind == "permission":
            _permission(raw, event)
        elif kind == "permission-withdrawn":
            event["tool_call_id"] = _opaque(raw.get("toolCallId"))
        elif kind == "usage":
            _usage(raw, event)
        elif kind == "ended":
            _ended(raw, event)
        else:
            raise _Invalid
    except _Invalid:
        raise ProtocolViolation("The connector sent an invalid session event.") from None
    return session_id, cast(AdapterEvent, event)


def _answer() -> ProgramError:
    return ProgramError("stream-invalid", "The connector sent an invalid answer.")


def decode_check(result: Mapping[str, Any]) -> Check:
    try:
        state = _choice(result.get("state"), ("ready", "blocked"))
        missing = result.get("missing")
        if not isinstance(missing, list) or len(missing) > 32:
            raise _Invalid
        reason = result.get("reason")
        if reason is not None:
            _choice(reason, _REASONS)
        elif state == "blocked":
            raise _Invalid
        if not {"toolVersion", "login", "detail"} <= result.keys():
            raise _Invalid
        return cast(
            Check,
            {
                "state": state,
                "tool_version": _optional_text(result["toolVersion"], 128),
                "login": _optional_text(result["login"], 256),
                "missing": tuple(_text(item, 256) for item in missing),
                "reason": reason,
                "detail": _optional_text(result["detail"], 512),
            },
        )
    except _Invalid:
        raise _answer() from None


def decode_opened(result: Mapping[str, Any]) -> Opened:
    try:
        return cast(
            Opened,
            {
                "native_id": _text(result.get("nativeId"), 512),
                "state": _choice(result.get("state"), ("ready", "pairing")),
            },
        )
    except _Invalid:
        raise _answer() from None


def decode_recovered(result: Mapping[str, Any]) -> Recovered:
    try:
        return cast(
            Recovered,
            {
                "native_id": _text(result.get("nativeId"), 512),
                "state": _choice(result.get("state"), ("ready", "pairing", "away", "closed")),
            },
        )
    except _Invalid:
        raise _answer() from None


@dataclass(frozen=True)
class _Route:
    session_id: str
    program: Program
    sink: EventSink


class ConnectorSessions:
    """Route session events from connector programs to the manager's sinks."""

    def __init__(self, processes: ProcessHost, host: Host) -> None:
        self.processes = processes
        self.host = host
        self._deliveries: dict[str, _Route] = {}
        self._sessions: dict[str, _Route] = {}
        processes.on_notification("session/event", self._event)
        processes.on_lost(self._lost)

    def client(self, spec: SessionSpec) -> SessionClient:
        return SessionClient(self, spec)

    def route(
        self, session_id: str, program: Program, sink: EventSink, delivery_id: str | None = None
    ) -> None:
        route = _Route(session_id, program, sink)
        if delivery_id is None:
            self._sessions[session_id] = route
        else:
            self._deliveries[delivery_id] = route

    def drop_delivery(self, delivery_id: str) -> None:
        self._deliveries.pop(delivery_id, None)

    def drop(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        for delivery_id in [
            key for key, route in self._deliveries.items() if route.session_id == session_id
        ]:
            del self._deliveries[delivery_id]

    async def reap_session(self, session_id: str) -> None:
        """Release a session's program side: its own program, or its place in a shared one."""
        try:
            if self.processes.setup.provider.process_scope == "session":
                program = self.processes.programs.get(f"session:{session_id}")
                if program is not None:
                    await self.processes.stop(program)
            else:
                program = self.processes.bound(session_id)
                wire = self.processes.wire_session(session_id)
                if program is not None and wire is not None:
                    try:
                        await program.request("session/close", {"session": wire, "forget": False})
                    except ProgramError:
                        self.host.log(
                            "Connector session close failed", fields={"session": session_id}
                        )
        finally:
            self.processes.unbind(session_id)
            self.drop(session_id)
            await self.processes.release(session_id)

    async def _lost(self, session_ids: frozenset[str], reason: ReasonCode) -> None:
        for session_id in session_ids:
            self.drop(session_id)

    async def _event(self, program: Program, params: Object) -> None:
        session_id, event = decode_event(params)
        delivery_id = event["delivery_id"]
        route = self._deliveries.get(delivery_id)
        by_delivery = route is not None and route.session_id == session_id
        if not by_delivery:
            route = self._sessions.get(session_id)
        if route is None or route.program is not program or route.session_id != session_id:
            self.host.log(
                "Connector session event dropped",
                fields={"program": program.key, "session": session_id, "kind": event["kind"]},
            )
            return
        if event["kind"] == "permission":
            event["settle"] = self._settle(program, session_id, delivery_id, event["id"])
        try:
            await route.sink(event)
        except Exception:
            # One rejected event must not stop a program that serves other sessions.
            self.host.log(
                "Connector session event rejected",
                fields={"program": program.key, "session": session_id, "kind": event["kind"]},
            )
        finally:
            if event["kind"] == "ended" and self._deliveries.get(delivery_id) is route:
                del self._deliveries[delivery_id]

    def _settle(
        self, program: Program, session_id: str, delivery_id: str, permission_id: str
    ) -> SettlePermission:
        async def settle(decision: PermissionDecision | None, /) -> None:
            if self.processes.bound(session_id) is not program:
                return
            try:
                await program.request(
                    "session/settle_permission",
                    {
                        "sessionId": session_id,
                        "deliveryId": delivery_id,
                        "permissionId": permission_id,
                        "decision": None if decision is None else dict(decision),
                    },
                )
            except ProgramError:
                self.host.log(
                    "Connector permission settlement failed", fields={"session": session_id}
                )

        return settle


class SessionClient:
    """One session's adapter verbs, sent to its connector program."""

    def __init__(self, sessions: ConnectorSessions, spec: SessionSpec) -> None:
        self._sessions = sessions
        self._processes = sessions.processes
        self._spec = spec
        self._ref: ConnectorRef | None = None

    async def _program(self) -> Program:
        if self._ref is None:
            self._ref = await self._processes.connector_ref(self._spec)
        return await self._processes.connector_program(self._ref, self._spec["id"])

    def _agent_ops(self, session_id: str) -> Object:
        server = self._sessions.host.agent_ops_server(session_id)
        return {
            "name": server["name"],
            "command": str(server["command"]),
            "args": list(server["args"]),
            "env": dict(server["env"]),
        }

    async def check(self) -> Check:
        program = await self._program()
        return decode_check(await program.request("session/check", {}))

    async def open(self, spec: SessionSpec) -> Opened:
        program = await self._program()
        wire = wire_spec(spec)
        opened = decode_opened(
            await program.request(
                "session/open", {"spec": wire, "agentOps": self._agent_ops(spec["id"])}
            )
        )
        self._processes.bind(
            spec["id"],
            program,
            {
                "spec": wire,
                "kind": "managed",
                "nativeId": opened["native_id"],
                "state": opened["state"],
                "toolVersion": None,
                "hasCompletedTurn": False,
            },
        )
        return opened

    async def _rebind(self, session: Session) -> Program:
        """Reattach a session whose program stopped while idle or was reaped."""
        program = await self._program()
        wire = _wire_session(session)
        recovered = decode_recovered(
            await program.request(
                "session/recover",
                {
                    "session": wire,
                    "openDeliveries": [],
                    "agentOps": self._agent_ops(session["spec"]["id"]),
                },
            )
        )
        if recovered["native_id"] != session["native_id"] or recovered["state"] != "ready":
            raise ProgramError("native-missing", "The connector could not resume the session.")
        self._processes.bind(session["spec"]["id"], program, wire)
        return program

    async def deliver(self, session: Session, delivery: Delivery, sink: EventSink) -> None:
        session_id = session["spec"]["id"]
        program = self._processes.bound(session_id)
        if program is None:
            program = await self._rebind(session)
        self._sessions.route(session_id, program, sink, delivery["id"])
        try:
            await program.request(
                "session/deliver",
                {"session": _wire_session(session), "delivery": _wire_delivery(delivery)},
            )
        except BaseException:
            self._sessions.drop_delivery(delivery["id"])
            raise

    async def interrupt(self, session: Session, delivery_id: str) -> bool:
        program = self._processes.bound(session["spec"]["id"])
        if program is None:
            return False
        result = await program.request(
            "session/interrupt", {"session": _wire_session(session), "deliveryId": delivery_id}
        )
        forwarded = result.get("forwarded")
        if not isinstance(forwarded, bool):
            raise _answer()
        return forwarded

    async def check_alive(self, session: Session) -> Liveness | None:
        """Ask the bound program whether the session's agent session is still alive."""
        session_id = session["spec"]["id"]
        program = self._processes.bound(session_id)
        if program is None or "keepalive" not in program.capabilities:
            return None
        try:
            result = await program.request("capability/keepalive/check", {"sessionId": session_id})
        except MethodNotFound:
            return None
        state = result.get("state")
        if state not in ("alive", "gone"):
            raise _answer()
        return cast(Liveness, state)

    async def set_permissions(self, session: Session, permissions: str) -> None:
        # A session with no bound program has no live native session to change.
        program = self._processes.bound(session["spec"]["id"])
        if program is None:
            return
        await program.request(
            "session/set_permissions",
            {"session": _wire_session(session), "permissions": permissions},
        )

    async def recover(
        self,
        session: Session,
        open_deliveries: Sequence[OpenDelivery],
        sink: EventSink,
    ) -> Recovered:
        session_id = session["spec"]["id"]
        program = await self._program()
        self._sessions.route(session_id, program, sink)
        for item in open_deliveries:
            self._sessions.route(session_id, program, sink, item["delivery"]["id"])
        wire = _wire_session(session)
        try:
            recovered = decode_recovered(
                await program.request(
                    "session/recover",
                    {
                        "session": wire,
                        "openDeliveries": [
                            {
                                "delivery": _wire_delivery(item["delivery"]),
                                "lastSequence": item["last_sequence"],
                            }
                            for item in open_deliveries
                        ],
                        "agentOps": self._agent_ops(session_id),
                    },
                )
            )
            self._processes.bind(
                session_id,
                program,
                {**wire, "nativeId": recovered["native_id"], "state": recovered["state"]},
            )
        except BaseException:
            self._sessions.drop(session_id)
            raise
        # The manager keeps only a ready answer, and a new native session only before
        # any completed turn. Anything else leaves the connector side closed and reaped.
        if recovered["state"] != "ready" or (
            recovered["native_id"] != session["native_id"] and session["has_completed_turn"]
        ):
            await self._sessions.reap_session(session_id)
        return recovered

    async def close(self, session: Session, *, forget: bool = False) -> None:
        session_id = session["spec"]["id"]
        program = self._processes.bound(session_id)
        try:
            if program is not None:
                await program.request(
                    "session/close", {"session": _wire_session(session), "forget": forget}
                )
        finally:
            self._processes.unbind(session_id)
            self._sessions.drop(session_id)
