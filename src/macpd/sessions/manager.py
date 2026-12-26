"""Serialized managed-session delivery and recovery."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4
from weakref import WeakValueDictionary

from macpd import registry
from macpd.agentops import OperationError
from macpd.agentops.handler import Handler
from macpd.ledger import Ledger, _event_payload, conflict, terminal_deliveries, timestamp
from macpd.ledger.permissions import EDIT_INPUTS
from macpd.sessions.adapter import (
    REASON_WORDING,
    AdapterError,
    AdapterEvent,
    Delivery,
    EventSink,
    KeepaliveCheck,
    OpenDelivery,
    Permission,
    PermissionDecision,
    PermissionPreset,
    Profile,
    ReasonCode,
    Session,
    SessionAdapter,
    SessionSpec,
    SessionState,
    SettlePermission,
    valid_level,
)
from macpd.sessions.frames import build_frame, render_frame
from macpd.sessions.intake import Intake
from macpd.sessions.limits import EVENT_TIMEOUT, PERMISSION_TIMEOUT, QUIT_GRACE, TURN_LIMIT
from macpd.sessions.proofs import Proofs
from macpd.store.kernel import Object, Principal
from macpd.store.wire import WireError, invalid

StopReason = Literal["interrupted", "timeout", "app-quit"]
DriverFactory = Callable[[SessionSpec, str], SessionAdapter]
# A provider's permission levels by provider id.
LevelLookup = Callable[[str], tuple[Object, ...]]
# A provider's keepalive policy by provider id, or None when it declares none.
KeepaliveLookup = Callable[[str], Object | None]
_REJECTED_ANSWER = frozenset({"request_closed", "unknown_request", "not_member"})
_UNUSABLE_ANSWER = frozenset({"invalid_payload", "invalid_plan", "wrong_operation"})
# A lost session whose restart failed waits this long before the next attempt.
RESTART_BACKOFF = timedelta(seconds=5)


def _spec(row: sqlite3.Row) -> SessionSpec:
    return {
        "id": row["id"],
        "name": row["name"],
        "folder": Path(row["folder"]),
        "profile": "neutral",
        "permissions": row["permissions"],
        "model": row["model_requested"],
        "brief": row["brief"],
        "conversation": row["conversation"],
    }


def _adapter_error(code: ReasonCode, detail: str) -> AdapterError:
    error = AdapterError(detail)
    error.code = code
    error.detail = detail
    return error


def _failure(reason: str) -> Object:
    return {"outcome": "interrupted" if reason == "interrupted" else "failed", "reason": reason}


class SessionManager:
    """Move requests through a managed adapter, with durable delivery boundaries."""

    def __init__(
        self,
        ledger: Ledger,
        driver: SessionAdapter | DriverFactory,
        *,
        clock: Callable[[], datetime] | None = None,
        reap: Callable[[str], Awaitable[None]] | None = None,
        levels: LevelLookup | None = None,
        keepalive: KeepaliveLookup | None = None,
    ) -> None:
        self.ledger = ledger
        self._lookup: LevelLookup = levels or (
            lambda provider_id: registry.permission_levels(registry.provider(provider_id))
        )
        self._keepalive: KeepaliveLookup = keepalive or (
            lambda provider_id: registry.keepalive_policy(registry.provider(provider_id))
        )
        # Each provider's levels as first read, so a pack edited on disk does not change what
        # MACP approves for live sessions, and a card does not re-read every manifest.
        self._level_cache: dict[str, tuple[Object, ...]] = {}
        self.store = ledger.store
        self.intake = Intake(ledger)
        self.handler = Handler(self.store)
        self.proofs = Proofs(ledger)
        self._provider = driver
        if clock is not None:
            ledger._clock = lambda: clock().astimezone(timezone.utc).isoformat()
        self._reap = reap
        self._lock = asyncio.Lock()
        self._drivers: dict[str, SessionAdapter] = {}
        self._callbacks: dict[str, SettlePermission] = {}
        self._native_callbacks: dict[tuple[str, int], SettlePermission] = {}
        self._withdrawn_through: dict[str, int] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._recovering = False
        self._closing = False
        self.start_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        # One permission level change at a time per session.
        self.permission_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Sessions whose level is changing take no new handoff, and a change waits for the
        # session's handoffs in flight, so no delivery carries a level older than the change.
        self._level_changing: set[str] = set()
        self._handing: dict[str, set[asyncio.Event]] = {}
        self._opening: set[str] = set()
        self._launching: set[str] = set()
        self._reaping: set[str] = set()
        self._interrupting: dict[str, asyncio.Task[None]] = {}
        self._lost: set[str] = set()
        self._restarts: dict[str, asyncio.Task[None]] = {}
        self._restart_after: dict[str, datetime] = {}
        # Keepalive: when each ready session was last checked, the checks in flight, and
        # the gone sessions to reload at once rather than when the next message arrives.
        self._alive_checked: dict[str, datetime] = {}
        # Each provider's keepalive policy as first read, so the tick reads no manifest.
        self._policies: dict[str, Object | None] = {}
        self._alive_checks: dict[str, asyncio.Task[None]] = {}
        self._reload: set[str] = set()

    def _now(self) -> datetime:
        return timestamp(self.ledger._now())

    def _levels(self, provider_id: str) -> tuple[Object, ...]:
        """A provider's permission levels, read once; a provider offering none is read again."""
        levels = self._level_cache.get(provider_id)
        if levels is None:
            levels = self._lookup(provider_id)
            if levels:
                self._level_cache[provider_id] = levels
        return levels

    def handoffs_in_flight(self, session_id: str) -> list[asyncio.Event]:
        """Events set when each of the session's claimed handoffs returns from the driver."""
        return list(self._handing.get(session_id, ()))

    def _new_driver(self, spec: SessionSpec, connector: str) -> SessionAdapter:
        provider = self._provider
        if hasattr(provider, "deliver"):
            return cast(SessionAdapter, provider)
        return provider(spec, connector)

    def _turn_deadline(self, delivery_id: str) -> datetime:
        handed = self.ledger.handoff_at(delivery_id)
        assert handed is not None
        return timestamp(handed) + TURN_LIMIT

    def _driver(self, spec: SessionSpec, connector: str) -> SessionAdapter:
        if spec["id"] not in self._drivers:
            self._drivers[spec["id"]] = self._new_driver(spec, connector)
        return self._drivers[spec["id"]]

    def _session(self, row: sqlite3.Row) -> Session:
        completed = self.store.row(
            """SELECT 1 FROM deliveries AS d
               LEFT JOIN native_turn_events AS e ON e.delivery = d.id AND e.kind = 'ended'
               WHERE d.session = ? AND (
                   d.state = 'answered' OR json_extract(e.payload, '$.outcome') = 'completed'
               ) LIMIT 1""",
            row["id"],
        )
        return {
            "spec": _spec(row),
            "kind": "managed",
            "native_id": row["native_id"],
            "state": cast(SessionState, row["state"]),
            "tool_version": row["tool_version"],
            "has_completed_turn": completed is not None,
        }

    async def create(
        self,
        principal: Principal,
        *,
        endpoint: str,
        conversation: str,
        name: str,
        folder: str | Path,
        profile: Profile = "neutral",
        permissions: PermissionPreset = "ask",
        model: str | None = None,
        brief: str | None = None,
        connector: str,
        adapter: str = "start",
        driver_version: str | None = None,
        declared_capabilities: Object | None = None,
        session_id: str | None = None,
        authorize: Callable[[], None] | None = None,
    ) -> sqlite3.Row:
        """Check and open a neutral session in an already-bound direct."""
        if profile != "neutral":
            raise _adapter_error("unsupported", "Managed sessions require the neutral profile")
        async with self._lock:
            if self._closing or endpoint in self._opening:
                raise conflict()
            self._check_direct(principal, endpoint, conversation)
            if not valid_level(permissions):
                raise conflict()
            self._opening.add(endpoint)

        session_id = session_id or "ses_" + uuid4().hex
        spec: SessionSpec = {
            "id": session_id,
            "name": name,
            "folder": Path(folder),
            "profile": profile,
            "permissions": permissions,
            "model": model,
            "brief": brief,
            "conversation": conversation,
        }
        driver = None
        attempted_open = False
        version = native = reason = detail = None
        try:
            driver = self._new_driver(spec, connector)
            try:
                check = await driver.check()
                version, reason, detail = check["tool_version"], check["reason"], check["detail"]
                if check["state"] == "ready":
                    if authorize is not None:
                        authorize()
                    attempted_open = True
                    opened = await driver.open(spec)
                    native = opened["native_id"] or None
                    if opened["state"] != "ready" or native is None:
                        reason = "launch-failed"
                    else:
                        reason = detail = None
                else:
                    reason = reason or "launch-failed"
            except AdapterError as error:
                reason, detail = error.code, error.detail
            except OSError:
                reason, detail = "launch-failed", "The managed adapter could not open a session"

            if attempted_open and reason is not None:
                attempted_open = False
                abandoned, native = native, None
                await self._close_opened(driver, spec, abandoned, version)
            async with self._lock:
                if self._closing:
                    raise conflict()
                with self.store.condition:
                    if authorize is not None:
                        authorize()
                    row = self.ledger.create_session(
                        principal,
                        connector=connector,
                        adapter=adapter,
                        kind="managed",
                        endpoint=endpoint,
                        conversation=conversation,
                        name=name,
                        folder=str(folder),
                        profile=profile,
                        permissions=permissions,
                        check_passed=native is not None,
                        reason=reason,
                        detail=detail,
                        native_id=native,
                        tool_version=version,
                        model_requested=model,
                        brief=brief,
                        session_id=session_id,
                        driver_version=driver_version,
                        declared_capabilities=declared_capabilities,
                    )
                if native is not None:
                    self._drivers[session_id] = driver
                return row
        except BaseException:
            if attempted_open and driver is not None:
                await self._close_opened(driver, spec, native, version)
            raise
        finally:
            self._opening.discard(endpoint)

    def _check_direct(self, principal: Principal, endpoint: str, conversation: str) -> None:
        with self.store.condition:
            actor = self.ledger._human(principal)
            self.store.access(actor, conversation)
            direct = self.store.row("SELECT kind FROM conversations WHERE id = ?", conversation)
            agent = self.store.row("SELECT trust, scope FROM endpoints WHERE id = ?", endpoint)
            if (
                direct is None
                or direct["kind"] != "direct"
                or agent is None
                or agent["trust"] == "owner"
                or agent["scope"] not in (None, conversation)
                or self.store.member(endpoint, conversation) is None
                or self.store.row("SELECT 1 FROM sessions WHERE endpoint = ?", endpoint)
            ):
                raise conflict()

    async def _close_opened(
        self,
        driver: SessionAdapter,
        spec: SessionSpec,
        native_id: str | None,
        version: str | None,
    ) -> None:
        session: Session | None = None
        if native_id is not None:
            session = {
                "spec": spec,
                "kind": "managed",
                "native_id": native_id,
                "state": "ready",
                "tool_version": version,
                "has_completed_turn": False,
            }
        await self._close_native(spec["id"], driver, session)

    async def _close_native(
        self,
        session_id: str,
        driver: SessionAdapter | None,
        session: Session | None,
    ) -> None:
        """Close the adapter with grace and reap host-owned side effects even before bind."""
        try:
            if driver is not None and session is not None:
                await asyncio.wait_for(driver.close(session), QUIT_GRACE.total_seconds())
        except (AdapterError, OSError, asyncio.TimeoutError):
            if self._reap is None:
                raise
        finally:
            if self._reap is not None:
                await self._reap(session_id)

    open = create

    async def retry(
        self,
        principal: Principal,
        delivery_id: str,
        *,
        authorize: Callable[[], None] | None = None,
    ) -> sqlite3.Row:
        async with self._lock:
            with self.store.condition:
                delivery = self.ledger._delivery(delivery_id)
                session = self.ledger._session(delivery["session"])
                if authorize is not None:
                    authorize()
                self.ledger._owner(principal, session)
                return self.intake.retry(delivery_id)

    def _delivery(self, row: sqlite3.Row) -> Delivery:
        frame = build_frame(self.ledger, row["id"])
        return {
            "id": row["id"],
            "frame": frame,
            "prompt": render_frame(frame),
            "expires_at": timestamp(row["expires"]),
        }

    def _sink(self, session_id: str, delivery_id: str | None = None) -> EventSink:
        async def receive(event: AdapterEvent, /) -> None:
            if delivery_id is not None and event["delivery_id"] != delivery_id:
                raise conflict()
            await self.event(session_id, event)

        return receive

    async def pump(self) -> None:
        """Consume committed inbox items and hand each eligible delivery over once."""
        async with self._lock:
            if self._closing or self._recovering:
                return
            self.intake.ingest()
            queued = self.intake.schedule()
            pending = [
                row
                for row in queued
                if row["id"] not in self._launching
                and row["session"] not in self._reaping
                and row["session"] not in self._level_changing
            ]
            self._launching.update(row["id"] for row in pending)
        await asyncio.gather(*(self._handoff(row["id"]) for row in pending))

    async def _handoff(self, delivery_id: str) -> None:
        handed: asyncio.Event | None = None
        try:
            async with self._lock:
                if self._closing or self._recovering:
                    return
                with self.store.condition:
                    row = self.ledger._delivery(delivery_id)
                    if (
                        row["state"] != "queued"
                        or self.ledger.handoff_at(delivery_id)
                        or row["session"] in self._reaping
                        or row["session"] in self._level_changing
                    ):
                        return
                    session_row = self.ledger._session(row["session"])
                    session = self._session(session_row)
                    if not session["native_id"]:
                        return
                    try:
                        delivery = self._delivery(row)
                    except WireError as error:
                        if error.code not in {"forbidden", "not_found"}:
                            raise
                        self.ledger.advance_delivery(delivery_id, "cancelled", attester="manager")
                        return
                allowed = cast(list[str], delivery["frame"]["allowed"])
                if not self.ledger.claim_managed_handoff(delivery_id, allowed_ops=allowed):
                    return
                handed = asyncio.Event()
                self._handing.setdefault(row["session"], set()).add(handed)
                delivery["expires_at"] = self._turn_deadline(delivery_id)
                driver = self._driver(session["spec"], session_row["connector"])
            try:
                await driver.deliver(session, delivery, self._sink(row["session"], delivery_id))
            except AdapterError as error:
                async with self._lock:
                    self._force_end(delivery_id, error.code)
            except OSError:
                async with self._lock:
                    self._force_end(delivery_id, "launch-failed")
        finally:
            self._launching.discard(delivery_id)
            if handed is not None:
                handed.set()
                waiting = self._handing[row["session"]]
                waiting.discard(handed)
                if not waiting:
                    del self._handing[row["session"]]

    def _schedule_callback(self, card: sqlite3.Row) -> None:
        if card["state"] == "pending":
            return
        callback = self._callbacks.pop(card["id"], None)
        if callback is None:
            return
        decision: PermissionDecision | None = None
        if card["state"] != "cancelled":
            decision = {"decision": "allow" if card["state"] == "allowed" else "deny"}
            if card["message"]:
                decision["message"] = card["message"]
            elif card["state"] == "expired":
                decision["message"] = "No answer"
            if card["rule"] and card["decided_by"]:
                decision["remember"] = True
        self._dispatch_callback(callback, decision, card_id=card["id"])

    def _dispatch_callback(
        self,
        callback: SettlePermission,
        decision: PermissionDecision | None,
        *,
        card_id: str | None = None,
    ) -> None:
        task = asyncio.create_task(self._continue_permission(callback, decision, card_id))
        self._tasks.add(task)
        task.add_done_callback(self._callback_done)

    async def _continue_permission(
        self,
        callback: SettlePermission,
        decision: PermissionDecision | None,
        card_id: str | None,
    ) -> None:
        if decision is not None and decision["decision"] == "allow" and card_id is not None:
            async with self._lock:
                with self.store.condition:
                    if not self._allow_is_current(card_id):
                        decision = None
        await callback(decision)

    def _allow_is_current(self, card_id: str) -> bool:
        card = self.store.row("SELECT * FROM permission_requests WHERE id = ?", card_id)
        if card is None or card["state"] != "allowed" or timestamp(card["expires"]) <= self._now():
            return False
        if (
            card["decided_by"] is None
            and card["rule"]
            and self.store.row("SELECT 1 FROM permission_rules WHERE id = ?", card["rule"]) is None
        ):
            return False
        session = self.ledger._session(card["session"])
        delivery_id = card["delivery"]
        if (
            session["active_delivery"] != delivery_id
            or self.ledger.managed_stop(delivery_id) is not None
            or self._now() >= self._turn_deadline(delivery_id)
            or self.ledger._delivery(delivery_id)["state"] not in {"delivered", "read"}
            or self.store.row(
                "SELECT 1 FROM native_turn_events WHERE delivery = ? AND kind = 'ended'",
                delivery_id,
            )
        ):
            return False
        item = self.store.row(
            "SELECT * FROM delivery_items WHERE delivery = ? AND ordinal = 1", delivery_id
        )
        return item is not None and self.ledger.managed_request_current(session, item)

    def _callback_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            task.get_loop().call_exception_handler(
                {"message": "Managed permission continuation failed"}
            )

    async def decide(
        self,
        principal: Principal,
        card_id: str,
        decision: str,
        *,
        remember: bool = False,
        message: str | None = None,
        authorize: Callable[[], None] | None = None,
    ) -> sqlite3.Row:
        async with self._lock:
            with self.store.condition:
                if authorize is not None:
                    authorize()
                card = self.ledger.decide_permission(
                    principal, card_id, decision, remember=remember, message=message
                )
            self._schedule_callback(card)
            return card

    async def event(self, session_id: str, event: AdapterEvent) -> None:
        """Durably journal a correlated event, then apply its ledger projection."""
        async with self._lock:
            delivery_id, seq, kind = event["delivery_id"], event["seq"], event["kind"]
            payload = {
                key: value
                for key, value in event.items()
                if key
                not in {
                    "delivery_id",
                    "seq",
                    "at",
                    "kind",
                    "settle",
                    "expires_at",
                    "tool_input",
                }
            }
            payload["native_at"] = event["at"].astimezone(timezone.utc).isoformat()
            if event["kind"] == "permission":
                expires = event.get("expires_at")
                payload["expires_at"] = (
                    expires.isoformat() if isinstance(expires, datetime) else None
                )
                self._record_permission_input(event, payload)
            with self.store.condition, self.store.write():
                delivery = self.ledger._delivery(delivery_id)
                if delivery["session"] != session_id or not self.ledger.handoff_at(delivery_id):
                    raise conflict()
                if delivery["state"] in terminal_deliveries():
                    if event["kind"] == "permission":
                        seen = self._withdrawn_through.get(delivery_id, 0)
                        if seq > max(seen, self.ledger.adapter_sequence(delivery_id)):
                            self._withdrawn_through[delivery_id] = seq
                            self._dispatch_callback(event["settle"], None)
                    return
                self._validate_order(delivery_id, seq, kind, payload)
                recorded = self.store.row(
                    "SELECT at FROM native_turn_events WHERE delivery = ? AND seq = ?",
                    delivery_id,
                    seq,
                )
                observed_at = recorded["at"] if recorded is not None else self.ledger._now()
                fresh = self.ledger.record_adapter_event(
                    delivery_id, seq, observed_at, kind, payload
                )
                pending = fresh or any(
                    row["seq"] == seq for row in self.ledger.pending_adapter_events(delivery_id)
                )
            if event["kind"] == "permission" and pending:
                self._native_callbacks.setdefault((delivery_id, seq), event["settle"])
            self._project_pending(delivery_id)

    def _record_permission_input(self, event: Permission, payload: Object) -> None:
        detail = event.get("detail")
        if isinstance(detail, dict):
            allowed = {"command", "path", "cwd"}
            if set(detail) - allowed:
                payload["action"] = "other"
            payload["detail"] = {key: value for key, value in detail.items() if key in allowed}

        native = event.get("tool_input")
        action, tool = event.get("action"), event.get("tool")
        if native is None:
            return
        if action == "command":
            if (
                not isinstance(native, Mapping)
                or not isinstance(detail, dict)
                or set(native) - {"command", "cwd"}
                or native.get("command") != detail.get("command")
                or "cwd" in native
                and native.get("cwd") != detail.get("cwd")
            ):
                payload["action"] = "other"
            return
        if (
            payload.get("action") != "edit"
            or not isinstance(tool, str)
            or tool not in EDIT_INPUTS
            or not isinstance(native, Mapping)
            or not isinstance(detail, dict)
            or set(native) - EDIT_INPUTS[tool]
        ):
            return
        required = {"content"} if tool == "Write" else {"old_string", "new_string"}
        path = native.get("file_path")
        if (
            isinstance(path, str)
            and path
            and path == detail.get("path")
            and all(isinstance(native.get(field), str) for field in required)
            and ("replace_all" not in native or isinstance(native["replace_all"], bool))
        ):
            payload["tool_input"] = {"file_path": path}

    def _validate_order(self, delivery: str, seq: int, kind: str, payload: Object) -> None:
        if seq <= self.ledger.adapter_sequence(delivery):
            return
        accepted = (
            self.store.row(
                """SELECT 1 FROM native_turn_events WHERE delivery = ? AND kind = 'accepted'""",
                delivery,
            )
            is not None
        )
        if kind == "accepted" and (accepted or seq != 1 or payload.get("evidence") == "read"):
            raise conflict()
        if (
            not accepted
            and kind != "accepted"
            and (kind != "ended" or payload.get("outcome") == "completed")
        ):
            raise conflict()

    def _project_pending(self, delivery_id: str) -> None:
        with self.store.condition:
            pending = self.ledger.pending_adapter_events(delivery_id)
        for row in pending:
            card = None
            terminal = row["kind"] == "ended"
            seq = row["seq"]
            try:
                with self.store.condition, self.store.write():
                    delivery = self.ledger._delivery(delivery_id)
                    if delivery["state"] not in terminal_deliveries():
                        card = self._project(
                            delivery, row["kind"], json.loads(row["payload"]), row["at"]
                        )
                    self.ledger.apply_adapter_event(delivery_id, seq)
                    self.store.inject("ledger_before_commit")
            except (WireError, KeyError, TypeError, json.JSONDecodeError):
                card = None
                # An invalid typed update cannot permanently block replay of this session.
                with self.store.condition, self.store.write():
                    delivery = self.ledger._delivery(delivery_id)
                    if delivery["state"] not in terminal_deliveries():
                        self._settle(
                            delivery, _failure("stream-invalid"), self.ledger._now(), native=False
                        )
                    self.ledger.apply_adapter_event(delivery_id, seq)
                    self.store.inject("ledger_before_commit")
                terminal = True
            callback = self._native_callbacks.pop((delivery_id, seq), None)
            if callback is not None:
                if card is None:
                    self._dispatch_callback(callback, None)
                else:
                    self._callbacks[card["id"]] = callback
            if card is not None:
                self._schedule_callback(card)
            if terminal:
                self._after_terminal(delivery_id)

    def _public_event(self, delivery: str, kind: str, payload: Object, at: str) -> Object:
        return self.ledger._event(delivery, kind, _event_payload(kind, payload), at)

    def _read(self, delivery: sqlite3.Row) -> None:
        if delivery["state"] == "delivered":
            self.ledger._advance_delivery(delivery["id"], "read", attester="manager")

    def _project(
        self, delivery: sqlite3.Row, kind: str, payload: Object, at: str
    ) -> sqlite3.Row | None:
        delivery_id, session_id = delivery["id"], delivery["session"]
        if kind == "accepted":
            self.ledger._advance_delivery(delivery_id, "delivered", attester="manager")
            self.ledger._advance_session(session_id, "working", delivery_id=delivery_id)
            self._prove(session_id, "deliver.wake", "presence")
        elif kind == "text":
            if not payload["block"]:
                return None
            self._read(delivery)
        elif kind == "activity":
            self._read(delivery)
            payload = self._merge_activity(delivery_id, payload)
        elif kind == "usage":
            payload = {
                **payload,
                "figures": {
                    "inputTokens": payload["figures"]["input_tokens"],
                    "outputTokens": payload["figures"]["output_tokens"],
                    "cacheReadTokens": payload["figures"]["cache_read_tokens"],
                    "cacheWriteTokens": payload["figures"]["cache_write_tokens"],
                    "contextTokens": payload["figures"]["context_tokens"],
                    "costUsd": payload["figures"]["cost_usd"],
                },
            }
            payload = _event_payload(kind, payload)
            self.ledger.record_managed_usage(delivery_id, payload)
        elif kind == "permission-withdrawn":
            call_id = payload.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                raise invalid()
            return self.ledger.withdraw_managed_permission(delivery_id, call_id, at)
        elif kind == "permission":
            if self.ledger.managed_stop(delivery_id) is not None:
                return None
            tool_call = payload.get("tool_call_id") or payload.get("id")
            if (
                not isinstance(tool_call, str)
                or not isinstance(payload.get("tool"), str)
                or not isinstance(payload.get("summary"), str)
                or not isinstance(payload.get("detail"), dict)
                or not isinstance(payload.get("action"), str)
                or not isinstance(payload.get("expires_at"), str)
            ):
                raise invalid()
            expires = min(
                timestamp(payload["expires_at"]),
                timestamp(at) + PERMISSION_TIMEOUT,
                self._turn_deadline(delivery_id),
            )
            self._prove(session_id, "permissions.routed")
            return self.ledger.open_permission(
                session_id,
                delivery_id,
                tool_call=tool_call,
                tool=payload["tool"],
                summary=payload["summary"],
                action=payload["action"],
                detail=payload["detail"],
                expires=expires.isoformat(),
                tool_input=payload.get("tool_input"),
                approves=self._approves(session_id),
                in_transaction=True,
            )
        elif kind == "ended":
            self._settle(delivery, payload, at)
            return None
        self._public_event(delivery_id, kind, payload, at)
        if kind in {"accepted", "text", "activity", "usage"}:
            self._prove_event_capabilities(session_id, delivery_id)
        return None

    def _approves(self, session_id: str) -> frozenset[str]:
        """The permission request kinds the session's level lets MACP approve without a card."""
        session = self.ledger._session(session_id)
        for level in self._levels(session["connector"]):
            if level["id"] == session["permissions"]:
                return frozenset(level["approves"])
        return frozenset()

    def _prove_event_capabilities(self, session_id: str, delivery_id: str) -> None:
        session = self.ledger._session(session_id)
        declaration = json.loads(session["declared_capabilities"])
        if not (declaration.get("turn.events") or declaration.get("evidence")):
            return
        kinds = {
            row["kind"]
            for row in self.store.rows(
                "SELECT DISTINCT kind FROM turn_events WHERE delivery = ?", delivery_id
            )
        }
        state = self.ledger._delivery(delivery_id)["state"]
        evidence = {"delivered"} if "accepted" in kinds else set()
        if state == "read":
            evidence.add("read")
        if "usage" in kinds:
            evidence.add("usage")
        for key, observed in (("turn.events", kinds), ("evidence", evidence)):
            choices = declaration.get(key)
            if isinstance(choices, list) and choices and set(choices) <= observed:
                self._prove(session_id, key)

    def _prove(self, session_id: str, *keys: str) -> None:
        for key in keys:
            self.proofs.record(
                session_id, key, result="proven", source="first-use", in_transaction=True
            )

    def _merge_activity(self, delivery_id: str, patch: Object) -> Object:
        rows = self.store.rows(
            "SELECT payload FROM turn_events WHERE delivery = ? AND kind = 'activity' ORDER BY seq DESC",
            delivery_id,
        )
        previous: Object = {}
        for row in rows:
            candidate = json.loads(row["payload"])
            if candidate["id"] == patch["id"]:
                previous = candidate
                break
        if previous and previous["origin"] != patch["origin"]:
            raise conflict()
        merged = {
            "kind": "tool",
            "title": patch.get("tool_kind") or "Tool",
            "status": "started",
            **previous,
            **patch,
        }
        merged["kind"] = patch.get("tool_kind", merged["kind"])
        if "detail" in patch:
            merged["detail"] = {**previous.get("detail", {}), **patch["detail"]}
        return merged

    def _closing_text(self, delivery_id: str) -> str:
        blocks: list[str] = []
        rows = self.store.rows(
            """SELECT kind, payload FROM turn_events WHERE delivery = ?
               AND kind IN ('text', 'activity') ORDER BY seq""",
            delivery_id,
        )
        for row in rows:
            payload = json.loads(row["payload"])
            if row["kind"] == "text":
                blocks.append(payload["block"])
            elif row["kind"] == "activity" and payload["origin"] == "external":
                blocks.clear()
        return "".join(blocks).strip()

    def _settle(
        self, delivery: sqlite3.Row, ended: Object, at: str, *, native: bool = True
    ) -> None:
        delivery_id, session_id = delivery["id"], delivery["session"]
        stop = self.ledger.managed_stop(delivery_id)
        if native and ended["outcome"] == "interrupted" and stop is not None:
            if stop[0] == "interrupted":
                self._prove(session_id, "turn.stop")
        # The agent's own report, not a stop or deadline the manager imposed.
        reported = native and stop is None
        if stop is not None:
            ended = _failure(stop[0])
        elif native and timestamp(at) >= self._turn_deadline(delivery_id):
            ended = _failure("timeout")
            reported = False
        outcome, reason = ended["outcome"], ended.get("reason")
        answered = False
        if outcome == "completed":
            reason = None
            closing = self._closing_text(delivery_id)
            if not closing or delivery["state"] != "read":
                reason = "no-reply"
            else:
                try:
                    self.handler.answer_in_transaction(
                        self.ledger,
                        session_id,
                        delivery_id,
                        {"text": closing},
                        observed_at=at,
                    )
                except OperationError as error:
                    if error.code in _REJECTED_ANSWER:
                        reason = "no-reply"
                    elif error.code in _UNUSABLE_ANSWER:
                        reason = "stream-invalid"
                    else:
                        raise
        elif outcome == "interrupted":
            reason = "interrupted"
        else:
            reason = reason or "stream-invalid"
            closing = self._closing_text(delivery_id) if reported else ""
            if closing and delivery["state"] == "read":
                # The agent's failure came after reply text: deliver the text and say so.
                note = f"\n\n[This reply may be incomplete. {REASON_WORDING[reason]}]"
                try:
                    self.handler.answer_in_transaction(
                        self.ledger,
                        session_id,
                        delivery_id,
                        {"text": closing + note},
                        observed_at=at,
                    )
                    answered = True
                except OperationError as error:
                    if error.code not in _REJECTED_ANSWER | _UNUSABLE_ANSWER:
                        raise
        self.ledger._cancel_delivery_permissions(delivery_id, at)
        if reason is not None:
            if not answered:
                target = "cancelled" if reason == "interrupted" else "failed"
                self.ledger._advance_delivery(
                    delivery_id, target, attester="manager", failure=reason
                )
            ended = {**ended, **_failure(reason), "detail": REASON_WORDING[reason]}
        if outcome == "interrupted" or stop is not None:
            self.ledger.record_managed_usage(delivery_id, None)
        self._public_event(delivery_id, "ended", ended, at)
        session = self.ledger._session(session_id)
        if session["active_delivery"] == delivery_id:
            self.ledger._advance_session(session_id, "ready")

    def _settled_callbacks(self, delivery_id: str) -> None:
        with self.store.condition:
            cards = self.store.rows(
                "SELECT * FROM permission_requests WHERE delivery = ? AND state != 'pending'",
                delivery_id,
            )
        for card in cards:
            self._schedule_callback(card)

    def _after_terminal(self, delivery_id: str) -> None:
        self._settled_callbacks(delivery_id)
        task = self._interrupting.get(delivery_id)
        if task is not None and task is not asyncio.current_task():
            del self._interrupting[delivery_id]
            task.cancel()

    def _force_end(self, delivery_id: str, reason: str) -> None:
        self._project_pending(delivery_id)
        with self.store.condition, self.store.write():
            row = self.ledger._delivery(delivery_id)
            if row["state"] not in terminal_deliveries():
                self._settle(row, _failure(reason), self.ledger._now(), native=False)
                self.store.inject("ledger_before_commit")
        self._after_terminal(delivery_id)

    def _open_turns(self) -> list[sqlite3.Row]:
        with self.store.condition:
            return [
                row
                for row in self.store.rows(
                    """SELECT d.* FROM deliveries AS d JOIN sessions AS s ON s.id = d.session
                       WHERE s.kind = 'managed' AND d.state IN ('queued', 'delivered', 'read')"""
                )
                if self.ledger.handoff_at(row["id"]) is not None
            ]

    def _request_stop(self, row: sqlite3.Row, reason: StopReason) -> bool:
        delivery_id = row["id"]
        self._project_pending(delivery_id)
        with self.store.condition, self.store.write():
            if self.ledger._delivery(delivery_id)["state"] in terminal_deliveries():
                return False
            now = self.ledger._now()
            fresh = self.ledger.record_managed_stop(delivery_id, reason, now)
            self.store.inject("ledger_before_commit")
        self._settled_callbacks(delivery_id)
        return fresh

    def _forward_stop(self, row: sqlite3.Row) -> None:
        delivery_id = row["id"]
        task = asyncio.create_task(self._interrupt(row))
        self._interrupting[delivery_id] = task
        task.add_done_callback(lambda result: self._interrupt_done(delivery_id, result))

    def _interrupt_done(self, delivery_id: str, task: asyncio.Task[None]) -> None:
        if self._interrupting.get(delivery_id) is task:
            del self._interrupting[delivery_id]
        if not task.cancelled() and task.exception() is not None:
            task.get_loop().call_exception_handler(
                {"message": "Managed interrupt forwarding failed"}
            )

    async def _interrupt(self, row: sqlite3.Row) -> None:
        with self.store.condition:
            current = self.ledger._delivery(row["id"])
            if current["state"] in terminal_deliveries():
                return
            session_row = self.ledger._session(row["session"])
            session = self._session(session_row)
        try:
            await self._driver(session["spec"], session_row["connector"]).interrupt(
                session, row["id"]
            )
        except (AdapterError, OSError):
            # The grace deadline still fences the slot and reaps the session.
            return

    async def stop(
        self,
        session_id: str,
        *,
        authorize: Callable[[], None] | None = None,
    ) -> bool:
        async with self._lock:
            with self.store.condition:
                if authorize is not None:
                    authorize()
                for row in self._open_turns():
                    if row["session"] == session_id and self._request_stop(row, "interrupted"):
                        break
                else:
                    return False
            self._forward_stop(row)
        await asyncio.sleep(0)
        return True

    def _quiet_deadline(self, row: sqlite3.Row, handed: str) -> datetime | None:
        delivery_id = row["id"]
        if self.store.row(
            "SELECT 1 FROM permission_requests WHERE delivery = ? AND state = 'pending'",
            delivery_id,
        ):
            return None
        events = self.store.rows(
            "SELECT kind, payload, at FROM turn_events WHERE delivery = ? ORDER BY seq",
            delivery_id,
        )
        open_calls: set[str] = set()
        last = timestamp(handed)
        for event in events:
            last = max(last, timestamp(event["at"]))
            if event["kind"] == "activity":
                activity = json.loads(event["payload"])
                if activity["origin"] == "external":
                    if activity["status"] == "started":
                        open_calls.add(activity["id"])
                    else:
                        open_calls.discard(activity["id"])
        return None if open_calls else last + EVENT_TIMEOUT

    async def pulse(self) -> None:
        """Process grace, turn, card and queue deadlines against the injected clock."""
        forwarded = False
        reap: list[sqlite3.Row] = []
        async with self._lock:
            if self._recovering:
                return
            for initial in self._open_turns():
                delivery_id = initial["id"]
                self._project_pending(delivery_id)
                with self.store.condition:
                    row = self.ledger._delivery(delivery_id)
                    handed = self.ledger.handoff_at(delivery_id)
                    if handed is None or row["state"] in terminal_deliveries():
                        continue
                    stop = self.ledger.managed_stop(delivery_id)
                    now = self._now()
                    expired_turn = now >= self._turn_deadline(delivery_id)
                    quiet = self._quiet_deadline(row, handed)
                if stop is not None:
                    if (
                        now >= timestamp(stop[1]) + QUIT_GRACE
                        and row["session"] not in self._reaping
                    ):
                        self._reaping.add(row["session"])
                        reap.append(row)
                elif expired_turn or (quiet is not None and now >= quiet):
                    if self._request_stop(row, "timeout"):
                        self._forward_stop(row)
                        forwarded = True
            for card in self.ledger.expire_permissions():
                self._schedule_callback(card)
        if forwarded:
            await asyncio.sleep(0)
        try:
            await asyncio.gather(*(self._reap_turn(row) for row in reap))
        finally:
            self._reaping.difference_update(row["session"] for row in reap)
        if self._closing:
            await self._close_quiet_sessions()
        else:
            self._restart_lost()
            self._check_alive()
            await self.pump()

    async def connector_lost(self, session_ids: Collection[str], reason: ReasonCode) -> None:
        """End the turns of sessions whose program stopped, and block them until needed."""
        async with self._lock:
            if self._closing:
                return
            for turn in self._open_turns():
                if turn["session"] in session_ids:
                    self._force_end(turn["id"], reason)
            for session_id in sorted(session_ids):
                with self.store.condition:
                    row = self.store.row("SELECT state FROM sessions WHERE id = ?", session_id)
                if row is None or row["state"] in {"blocked", "stopped", "lost"}:
                    continue
                self.ledger.advance_session(
                    session_id,
                    "blocked",
                    reason=reason,
                    detail="The connector program stopped unexpectedly.",
                )
                self._lost.add(session_id)

    def _restart_lost(self) -> None:
        """Start recovering a lost session once a request waits for it.

        Each restart runs as its own task, so a program that hangs while starting
        or recovering never holds up the tick for other sessions.
        """
        now = self._now()
        for session_id in sorted(self._lost):
            if session_id in self._restarts or session_id in self._reaping:
                continue
            with self.store.condition:
                row = self.store.row("SELECT * FROM sessions WHERE id = ?", session_id)
                needed = self.store.row(
                    """SELECT 1 FROM deliveries WHERE session = ? AND state = 'held'
                       AND held_reason = 'blocked' LIMIT 1""",
                    session_id,
                )
            if row is None or row["state"] != "blocked":
                self._lost.discard(session_id)
                self._restart_after.pop(session_id, None)
                continue
            retry = self._restart_after.get(session_id)
            if (needed is None and session_id not in self._reload) or (
                retry is not None and now < retry
            ):
                continue
            task = asyncio.create_task(self._restart(row))
            self._restarts[session_id] = task
            self._tasks.add(task)
            task.add_done_callback(self._restart_done)

    async def _restart(self, row: sqlite3.Row) -> None:
        session_id = row["id"]
        # A reload is attempted once; later attempts wait for a message.
        self._reload.discard(session_id)
        try:
            await self._recover_session(row)
        finally:
            # Any failed attempt, including a recover that timed out after a good start.
            self._restart_after[session_id] = self._now() + RESTART_BACKOFF
        with self.store.condition:
            state = self.ledger._session(session_id)["state"]
        if state != "blocked":
            self._lost.discard(session_id)
            self._restart_after.pop(session_id, None)

    def _check_alive(self) -> None:
        """Ask the connector whether each idle ready session's agent session still lives.

        A check goes only to the program the session is bound to and never prompts the
        agent. Each runs as its own task, so a slow answer never holds up the tick.
        """
        now = self._now()
        busy = {row["session"] for row in self._open_turns()}
        with self.store.condition:
            rows = self.store.rows(
                """SELECT * FROM sessions WHERE kind = 'managed' AND state = 'ready'
                   AND native_id IS NOT NULL AND active_delivery IS NULL"""
            )
        ready = {row["id"] for row in rows}
        for session_id in self._alive_checked.keys() - ready:
            del self._alive_checked[session_id]
        for row in rows:
            session_id = row["id"]
            if (
                session_id in busy
                or session_id in self._reaping
                or session_id in self._restarts
                or session_id in self._lost
                or session_id in self._level_changing
                or session_id in self._alive_checks
                or self._handing.get(session_id)
            ):
                continue
            provider_id = row["connector"]
            if provider_id not in self._policies:
                self._policies[provider_id] = self._keepalive(provider_id)
            policy = self._policies[provider_id]
            if policy is None:
                continue
            last = self._alive_checked.get(session_id)
            if last is None:
                self._alive_checked[session_id] = now
                continue
            if now - last < timedelta(seconds=policy["intervalSeconds"]):
                continue
            self._alive_checked[session_id] = now
            driver = self._driver(_spec(row), row["connector"])
            if not isinstance(driver, KeepaliveCheck):
                continue
            task = asyncio.create_task(self._alive(row, driver, policy))
            self._alive_checks[session_id] = task
            self._tasks.add(task)
            task.add_done_callback(self._alive_done)

    async def _alive(self, row: sqlite3.Row, driver: KeepaliveCheck, policy: Object) -> None:
        session_id = row["id"]
        with self.store.condition:
            session = self._session(row)
        try:
            state = await driver.check_alive(session)
        except AdapterError:
            return
        if state != "gone":
            return
        async with self._lock:
            if self._closing or session_id in self._reaping:
                return
            with self.store.condition:
                current = self.ledger._session(session_id)
            if current["state"] != "ready" or current["active_delivery"] is not None:
                return
            if any(turn["session"] == session_id for turn in self._open_turns()):
                return
            reload = policy["onIdle"] == "reload"
            self.ledger.advance_session(
                session_id,
                "blocked",
                reason="not-listening",
                detail="The agent session stopped and is reloading."
                if reload
                else "The agent session stopped. It reloads when the next message arrives.",
            )
            self._lost.add(session_id)
            if reload:
                self._reload.add(session_id)

    def _alive_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        for session_id, check in list(self._alive_checks.items()):
            if check is task:
                del self._alive_checks[session_id]
        if not task.cancelled() and task.exception() is not None:
            task.get_loop().call_exception_handler({"message": "Managed session check failed"})

    async def _end_restart(self, session_id: str) -> None:
        """Cancel a session's restart and wait until it has let go of the program.

        The caller holds the session in `_reaping`, so no new restart starts, and
        its reap afterwards releases whatever the cancelled restart had set up.
        """
        task = self._restarts.get(session_id)
        if task is not None:
            task.cancel()
            await asyncio.wait({task})

    def _restart_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        for session_id, restart in list(self._restarts.items()):
            if restart is task:
                del self._restarts[session_id]
        if not task.cancelled() and task.exception() is not None:
            task.get_loop().call_exception_handler({"message": "Managed session restart failed"})

    async def _reap_turn(self, row: sqlite3.Row) -> None:
        session_id = row["session"]
        if self._reap is not None:
            await self._reap(session_id)
        else:
            with self.store.condition:
                session_row = self.ledger._session(session_id)
                session = self._session(session_row)
            await self._driver(session["spec"], session_row["connector"]).close(session)
        async with self._lock:
            if self._closing and self._reap is None:
                self._drivers.pop(session_id, None)
            stop = self.ledger.managed_stop(row["id"])
            if stop is not None:
                self._force_end(row["id"], stop[0])

    async def recover(self) -> None:
        """Reconcile old handed turns. Never hand back a possibly executed request."""
        async with self._lock:
            if self._recovering or self._closing:
                raise conflict()
            self._recovering = True
        try:
            with self.store.condition:
                sessions = self.store.rows(
                    """SELECT * FROM sessions WHERE kind = 'managed' AND native_id IS NOT NULL
                       AND state NOT IN ('stopped', 'lost') ORDER BY id"""
                )
            for row in sessions:
                await self._recover_session(row)
        finally:
            async with self._lock:
                self._recovering = False
        await self.pump()

    def _recovery_delivery(self, row: sqlite3.Row) -> Delivery:
        deadline = self._turn_deadline(row["id"])
        try:
            delivery = self._delivery(row)
            delivery["expires_at"] = deadline
            return delivery
        except WireError as error:
            if error.code not in {"forbidden", "not_found"}:
                raise
            # Recovery correlates evidence by delivery ID. It never resubmits this prompt.
            return {"id": row["id"], "expires_at": deadline, "frame": {}, "prompt": ""}

    async def _recover_session(self, row: sqlite3.Row) -> None:
        session_id = row["id"]
        async with self._lock:
            turns = [turn for turn in self._open_turns() if turn["session"] == session_id]
            open_deliveries: list[OpenDelivery] = [
                {
                    "delivery": self._recovery_delivery(turn),
                    "last_sequence": self.ledger.adapter_sequence(turn["id"]),
                }
                for turn in turns
            ]
            session = self._session(row)
        error = None
        recovered = None
        try:
            recovered = await self._driver(session["spec"], row["connector"]).recover(
                session, open_deliveries, self._sink(session_id)
            )
        except AdapterError as exc:
            error = exc
        except OSError:
            error = _adapter_error(
                "launch-failed", "The managed adapter could not recover the session"
            )
        async with self._lock:
            for turn in turns:
                self._force_end(turn["id"], "service-restart")
            current = self._session(self.ledger._session(session_id))
            if error is not None:
                if error.code == "native-missing" and current["has_completed_turn"]:
                    self.ledger.advance_session(
                        session_id, "lost", reason=error.code, detail=error.detail
                    )
                elif current["state"] != "blocked":
                    self.ledger.advance_session(
                        session_id, "blocked", reason=error.code, detail=error.detail
                    )
            elif recovered is not None:
                if recovered["native_id"] != row["native_id"]:
                    if current["has_completed_turn"]:
                        self.ledger.advance_session(session_id, "lost", reason="native-missing")
                        return
                    self.ledger.bind_managed_native(
                        session_id, recovered["native_id"], expected_native_id=row["native_id"]
                    )
                if recovered["state"] != "ready":
                    target = "lost" if current["has_completed_turn"] else "blocked"
                    if current["state"] != target:
                        self.ledger.advance_session(session_id, target, reason="native-missing")
                elif current["state"] == "blocked" and row["check_passed"]:
                    self.ledger.advance_session(session_id, "ready")

    async def shutdown(self) -> None:
        """Fence dispatch and start app-quit interrupts; pulse enforces the grace."""
        async with self._lock:
            self._closing = True
            turns = [row for row in self._open_turns() if self._request_stop(row, "app-quit")]
            for row in turns:
                self._forward_stop(row)
        if turns:
            await asyncio.sleep(0)
        await self._close_quiet_sessions()

    async def _close_quiet_sessions(self) -> None:
        async with self._lock:
            busy = {row["session"] for row in self._open_turns()} | self._reaping
            quiet = [(sid, driver) for sid, driver in self._drivers.items() if sid not in busy]
            for sid, _ in quiet:
                del self._drivers[sid]
        for sid, driver in quiet:
            with self.store.condition:
                row = self.ledger._session(sid)
                if row["native_id"] is None:
                    continue
                session = self._session(row)
            await driver.close(session)
