"""Deterministic, opt-in session adapter for service tests and previews."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from macpd.sessions.adapter import (
    AdapterError,
    AdapterEvent,
    Check,
    Delivery,
    EventSink,
    Host,
    OpenDelivery,
    Opened,
    PermissionDecision,
    Recovered,
    Session,
    SessionSpec,
)


@dataclass
class FakeTurn:
    delivery: Delivery
    sink: EventSink
    native_id: str
    sequence: int = 0
    ended: bool = False
    cancelled: bool = False
    permission_settlements: dict[str, PermissionDecision | None] = field(default_factory=dict)


class FakeAdapter:
    """A manually driven native peer with no subprocess, I/O, or background tasks.

    A test advances the peer after the manager has returned from each verb.
    Cancelling and settling are independent, as they are on a native route.
    """

    def __init__(self, host: Host) -> None:
        self.host = host
        self.check_result: Check = {
            "state": "ready",
            "tool_version": "1.0.0",
            "login": None,
            "missing": (),
            "reason": None,
            "detail": None,
        }
        self.opened: list[SessionSpec] = []
        self.deliveries: list[Delivery] = []
        self.turns: dict[str, FakeTurn] = {}
        self.interrupts: list[str] = []
        self.closed: list[str] = []
        self.recoveries: list[str] = []
        self.levels: list[tuple[str, str]] = []
        self.ignore_stop = False
        self.deliver_error: AdapterError | None = None
        self.recover_error: AdapterError | None = None
        self.permissions_error: AdapterError | None = None
        self.scripts: dict[str, deque[dict[str, Any]]] = {}

    async def check(self) -> Check:
        return self.check_result.copy()

    async def open(self, spec: SessionSpec) -> Opened:
        self.opened.append(spec.copy())
        return {"native_id": f"fake-{spec['id']}", "state": "ready"}

    async def deliver(self, session: Session, delivery: Delivery, sink: EventSink) -> None:
        if self.deliver_error is not None:
            raise self.deliver_error
        delivery_id = delivery["id"]
        if delivery_id in self.turns:
            raise AssertionError(f"Duplicate native delivery {delivery_id}")
        self.deliveries.append(delivery)
        self.turns[delivery_id] = FakeTurn(delivery, sink, session["native_id"])

    async def interrupt(self, session: Session, delivery_id: str) -> bool:
        self.interrupts.append(delivery_id)
        if self.ignore_stop:
            return False
        self.turns[delivery_id].cancelled = True
        return True

    async def recover(
        self, session: Session, open_deliveries: Sequence[OpenDelivery], sink: EventSink
    ) -> Recovered:
        self.recoveries.append(session["spec"]["id"])
        if self.recover_error is not None:
            raise self.recover_error
        for item in open_deliveries:
            delivery = item["delivery"]
            self.turns[delivery["id"]] = FakeTurn(
                delivery, sink, session["native_id"], item["last_sequence"]
            )
        return {"native_id": session["native_id"], "state": "ready"}

    async def close(self, session: Session, *, forget: bool = False) -> None:
        self.closed.append(session["spec"]["id"])

    async def set_permissions(self, session: Session, permissions: str) -> None:
        if self.permissions_error is not None:
            raise self.permissions_error
        self.levels.append((session["spec"]["id"], permissions))

    async def emit(self, delivery_id: str, kind: str, **payload: Any) -> None:
        turn = self.turns[delivery_id]
        if turn.ended:
            raise AssertionError(f"Native delivery {delivery_id} has already settled")
        turn.sequence += 1
        event = {
            **payload,
            "kind": kind,
            "delivery_id": delivery_id,
            "seq": turn.sequence,
            "at": self.host.now(),
        }
        if kind == "ended":
            turn.ended = True
        await turn.sink(cast(AdapterEvent, event))

    async def permission(self, delivery_id: str, permission_id: str, **payload: Any) -> None:
        turn = self.turns[delivery_id]

        async def settle(decision: PermissionDecision | None) -> None:
            if permission_id in turn.permission_settlements:
                raise AssertionError(f"Native permission {permission_id} settled twice")
            turn.permission_settlements[permission_id] = decision

        await self.emit(delivery_id, "permission", **payload, id=permission_id, settle=settle)

    def script(self, delivery_id: str, *events: dict[str, Any]) -> None:
        self.scripts.setdefault(delivery_id, deque()).extend(events)

    async def step(self, delivery_id: str) -> None:
        event = self.scripts[delivery_id].popleft().copy()
        kind = event.pop("kind")
        if kind == "permission":
            permission_id = event.pop("id")
            await self.permission(delivery_id, permission_id, **event)
        else:
            await self.emit(delivery_id, kind, **event)

    async def die(self, delivery_id: str) -> None:
        await self.emit(delivery_id, "ended", outcome="failed", reason="stream-invalid")
