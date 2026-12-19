"""Authenticated human writes for opt-in managed sessions."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path
from sqlite3 import Row
from typing import TYPE_CHECKING
from uuid import uuid4

from macpd import registry
from macpd.ledger import conflict, views
from macpd.sessions.adapter import AdapterError, Session, SessionAdapter
from macpd.sessions.manager import _spec
from macpd.store.kernel import Object, Principal, Store
from macpd.store.wire import (
    WireError,
    encode,
    forbidden,
    invalid,
    missing,
    unauthorized,
    unsupported,
)

if TYPE_CHECKING:
    from macpd.sessions.manager import SessionManager

_ADAPTER = "start"
# What a session served through the Sessions interface declares. The provider manifest has no
# session declarations, and the process protocol carries none for a connector to send.
_DECLARES: Object = {
    "deliver.wake": "idle",
    "turn.stop": True,
    "turn.events": ["text", "activity"],
    "permissions.routed": True,
    "guide.plan": True,
    "presence": "exact",
    "evidence": ["delivered", "read", "usage"],
}
_START_FIELDS = (
    "connector",
    "adapter",
    "name",
    "folder",
    "profile",
    "permissions",
    "model",
    "brief",
)


def _actor(manager: SessionManager, principal: Principal) -> Principal:
    with manager.store.condition:
        actor = manager.ledger._human(principal)
        if actor.scope is not None:
            raise forbidden()
        return actor


def _confirm_actor(authorize: Callable[[], Principal], actor: Principal) -> None:
    if authorize().endpoint_id != actor.endpoint_id:
        raise unauthorized()


def _owned(manager: SessionManager, principal: Principal, session_id: str) -> Row:
    row = manager.ledger._session(session_id)
    manager.ledger._owner(principal, row)
    if row["kind"] != "managed":
        raise unsupported()
    return row


def _view(manager: SessionManager, actor: Principal, session_id: str) -> Object:
    with manager.store.condition:
        return views.session(manager.store, actor, session_id)


def _dry_run(folder: Path | None, level: Object) -> Object:
    warnings = []
    if folder is None:
        warnings.append({"code": "folder-missing", "text": "The selected folder is unavailable."})
    warnings.append({"code": "permission-preset", "text": level["description"]})
    if level["runsCommandsWithoutAsking"]:
        warnings.append(
            {
                "code": "runs-commands",
                "text": "At this permission level the agent can run commands without asking.",
            }
        )
    if folder is not None and (folder / ".mcp.json").exists():
        warnings.append(
            {
                "code": "project-mcp",
                "text": "The project provides MCP server configuration.",
            }
        )
    return {"warnings": warnings}


def _folder(value: str) -> Path | None:
    path = Path(value)
    if not path.is_absolute() or "\0" in value:
        raise invalid()
    try:
        path = path.resolve(strict=True)
        if path.is_dir() and os.access(path, os.R_OK | os.X_OK):
            return path
    except (OSError, RuntimeError):
        pass
    return None


def _reserve(store: Store, actor: Principal, key: str, digest: str, provider: Object) -> Row:
    with store.condition, store.write():
        suffix = uuid4().hex
        session_id, endpoint, direct, topic = (
            f"ses_{suffix}",
            f"agent_{suffix}",
            f"dm_{suffix}",
            f"topic_{suffix}",
        )
        # The core starts this session through a connector, so it is verified at birth, with
        # the label its provider's manifest declares.
        store.identity.insert_started(
            endpoint, provider=provider["id"], label=registry.label(provider), scope=direct
        )
        store.run(
            "INSERT INTO conversations(id, kind, name) VALUES (?, 'direct', ?)",
            direct,
            direct,
        )
        store.run("INSERT INTO topics(id, conversation) VALUES (?, ?)", topic, direct)
        for participant in (actor.endpoint_id, endpoint):
            store.run("INSERT INTO membership VALUES (?, ?, 1, 1, 1, 0)", direct, participant)
        store.run(
            """INSERT INTO managed_session_starts(owner, key, digest, session, endpoint, conversation)
               VALUES (?, ?, ?, ?, ?, ?)""",
            actor.endpoint_id,
            key,
            digest,
            session_id,
            endpoint,
            direct,
        )
        result = store.row(
            "SELECT * FROM managed_session_starts WHERE owner = ? AND key = ?",
            actor.endpoint_id,
            key,
        )
        assert result is not None
        return result


async def start(
    manager: SessionManager,
    authorize: Callable[[], Principal],
    value: Object,
    *,
    providers: tuple[Path, ...] | None = None,
    connectors: AbstractSet[str] | None = None,
) -> tuple[int, Object]:
    """Start a session of any provider in ``providers``.

    ``connectors`` is the set of connector ids the process host can run; a provider whose
    connector is not in it is unsupported. None means an in-process driver serves every
    provider.
    """
    actor = _actor(manager, authorize())
    provider = registry.provider(value["connector"], providers)
    if (
        provider is None
        or value["adapter"] != _ADAPTER
        or (connectors is not None and provider["connector"]["id"] not in connectors)
    ):
        raise unsupported()
    if value["profile"] != "neutral" or "conversation" in value:
        raise unsupported()
    if not value["name"].strip() or ("model" in value and not value["model"].strip()):
        raise invalid()
    # The level must be one the provider declares, read through the manager so that start,
    # auto-approval and level changes see the same levels.
    level = next(
        (item for item in manager._levels(provider["id"]) if item["id"] == value["permissions"]),
        None,
    )
    if level is None:
        raise invalid()
    if value.get("dryRun"):
        return 200, _dry_run(_folder(value["folder"]), level)
    key = value["idempotencyKey"]
    digest = hashlib.sha256(
        encode(
            {name: value[name] for name in _START_FIELDS if name in value},
            sort_keys=True,
        )
    ).hexdigest()
    gate = manager.start_locks.setdefault((actor.endpoint_id, key), asyncio.Lock())

    async with gate:
        store = manager.store
        with store.condition:
            _confirm_actor(authorize, actor)
            receipt = store.row(
                "SELECT * FROM managed_session_starts WHERE owner = ? AND key = ?",
                actor.endpoint_id,
                key,
            )
            if receipt is not None:
                if receipt["digest"] != digest:
                    raise WireError(
                        409,
                        "idempotency_conflict",
                        "This key already identifies a different session start.",
                    )
                if store.row("SELECT 1 FROM sessions WHERE id = ?", receipt["session"]):
                    return 200, views.session(store, actor, receipt["session"])
        folder = _folder(value["folder"])
        if folder is None:
            raise invalid()
        if receipt is None:
            with store.condition:
                _confirm_actor(authorize, actor)
                receipt = _reserve(store, actor, key, digest, provider)
        row = await manager.create(
            actor,
            endpoint=receipt["endpoint"],
            conversation=receipt["conversation"],
            session_id=receipt["session"],
            name=value["name"],
            folder=folder,
            permissions=value["permissions"],
            model=value.get("model"),
            brief=value.get("brief"),
            connector=provider["id"],
            adapter=_ADAPTER,
            driver_version="1",
            declared_capabilities=_DECLARES,
            authorize=lambda: _confirm_actor(authorize, actor),
        )
        store.inject("managed_start_after_commit")
        return 201, _view(manager, actor, row["id"])


def _level_change(manager: SessionManager, row: Row, level: str) -> bool:
    """Whether moving the session to ``level`` changes it; raise when the move is refused.

    The target must be a level the provider declares. Both it and the current level, while
    the provider still declares that, must be changeable after start.
    """
    if level == row["permissions"]:
        return False
    levels = {item["id"]: item for item in manager._levels(row["connector"])}
    target = levels.get(level)
    if target is None:
        raise invalid()
    current = levels.get(row["permissions"])
    if not target["changeable"] or (current is not None and not current["changeable"]):
        raise unsupported()
    return True


def _turn_open(manager: SessionManager, session_id: str) -> bool:
    return any(turn["session"] == session_id for turn in manager._open_turns())


async def _restore(driver: SessionAdapter, session: Session) -> None:
    """Best effort: return the native side to the recorded level after a change failed late."""
    try:
        await driver.set_permissions(session, session["spec"]["permissions"])
    except (AdapterError, OSError, asyncio.TimeoutError):
        pass


async def _set_level(
    manager: SessionManager,
    actor: Principal,
    session_id: str,
    level: str,
    authorize: Callable[[], Principal],
    *,
    between_turns: bool,
    apply: Callable[[Row], None] | None = None,
) -> bool:
    """Apply a permission level natively first, then record it; whether it changed the level.

    The session takes no new handoff while the level changes, and the change waits for the
    handoffs already in flight, so no delivery reaches the connector with the old level after
    the native change. A refused change keeps the recorded level, and a change refused after
    the native call, or one whose native outcome is unknown, asks the connector to return to
    it. ``between_turns`` refuses the change while a turn is open. ``apply`` runs in the
    transaction that records the level, so its writes land only with the level.
    """
    store = manager.store
    gate = manager.permission_locks.setdefault(session_id, asyncio.Lock())

    def current() -> Row:
        _confirm_actor(authorize, actor)
        row = _owned(manager, actor, session_id)
        if (
            row["state"] in {"stopped", "lost"}
            or session_id in manager._reaping
            or session_id in manager._restarts
        ):
            raise conflict()
        return row

    def refuse_open_turn() -> None:
        if between_turns and _turn_open(manager, session_id):
            raise conflict()

    async with gate:
        async with manager._lock:
            with store.condition:
                row = current()
                if level == row["permissions"]:
                    return False
                refuse_open_turn()
                _level_change(manager, row, level)
                manager._level_changing.add(session_id)
                handing = manager.handoffs_in_flight(session_id)
        try:
            await asyncio.gather(*(handed.wait() for handed in handing))
            async with manager._lock:
                with store.condition:
                    row = current()
                    refuse_open_turn()
                    driver = manager._drivers.get(session_id) if row["native_id"] else None
                    session = manager._session(row) if driver is not None else None
            if driver is not None:
                assert session is not None
                changed: Session = {**session, "spec": {**session["spec"], "permissions": level}}
                try:
                    await driver.set_permissions(changed, level)
                except AdapterError as error:
                    if error.code == "unsupported":
                        raise unsupported() from error
                    await _restore(driver, session)
                    raise conflict() from error
                except (OSError, asyncio.TimeoutError) as error:
                    await _restore(driver, session)
                    raise conflict() from error
            try:
                async with manager._lock:
                    with store.condition, store.write():
                        row = current()
                        refuse_open_turn()
                        bound = manager._drivers.get(session_id) if row["native_id"] else None
                        if bound is not driver:
                            raise conflict()
                        if apply is not None:
                            apply(row)
                        store.run(
                            "UPDATE sessions SET permissions = ? WHERE id = ?", level, session_id
                        )
                        store.inject("ledger_before_commit")
            except Exception:
                if driver is not None:
                    assert session is not None
                    await _restore(driver, session)
                raise
        finally:
            manager._level_changing.discard(session_id)
    return True


async def patch(
    manager: SessionManager,
    authorize: Callable[[], Principal],
    session_id: str,
    value: Object,
) -> Object:
    actor = _actor(manager, authorize())
    if any(not value[key].strip() for key in ("name", "model") if key in value):
        raise invalid()
    store = manager.store
    level = value.get("permissions")

    def check(row: Row) -> bool:
        if row["state"] in {"stopped", "lost"} or session_id in manager._reaping:
            raise conflict()
        change_model = value.get("model", row["model_requested"]) != row["model_requested"]
        if change_model:
            capabilities = manager.proofs.resolve(session_id)
            if (
                not capabilities["values"].get("model.choice")
                or "model.choice" in capabilities["assumed"]
            ):
                raise unsupported()
        change_level = level is not None and _level_change(manager, row, level)
        if (change_model or change_level) and _turn_open(manager, session_id):
            raise conflict()
        return change_level

    def write(row: Row) -> None:
        store.run(
            "UPDATE sessions SET name = ?, model_requested = ? WHERE id = ?",
            value.get("name", row["name"]),
            value.get("model", row["model_requested"]),
            session_id,
        )

    def write_with_level(row: Row) -> None:
        check(row)
        write(row)

    async with manager._lock:
        with store.condition:
            _confirm_actor(authorize, actor)
            change_level = check(_owned(manager, actor, session_id))
    # A level change goes through the same native path as the set-permissions action, and
    # the other fields are written in the transaction that records the level.
    if change_level:
        assert level is not None
        if await _set_level(
            manager,
            actor,
            session_id,
            level,
            authorize,
            between_turns=True,
            apply=write_with_level,
        ):
            return _view(manager, actor, session_id)
    async with manager._lock:
        with store.condition, store.write():
            _confirm_actor(authorize, actor)
            row = _owned(manager, actor, session_id)
            # Another level change since the check wins over this one.
            if check(row):
                raise conflict()
            write(row)
            store.inject("ledger_before_commit")
        return _view(manager, actor, session_id)


async def _check(
    manager: SessionManager,
    actor: Principal,
    session_id: str,
    authorize: Callable[[], Principal],
) -> None:
    store = manager.store
    async with manager._lock:
        with store.condition:
            _confirm_actor(authorize, actor)
            row = _owned(manager, actor, session_id)
            if (
                row["state"] in {"stopped", "lost"}
                or session_id in manager._reaping
                or any(turn["session"] == session_id for turn in manager._open_turns())
            ):
                raise conflict()
            if row["native_id"] is None:
                driver = manager._new_driver(_spec(row), row["connector"])
            else:
                driver = manager._driver(_spec(row), row["connector"])
            manager._reaping.add(session_id)
    spec = _spec(row)
    native = version = reason = detail = None
    attempted_open = False
    try:
        try:
            result = await driver.check()
            version = result["tool_version"]
            if result["state"] != "ready":
                reason, detail = result["reason"] or "launch-failed", result["detail"]
            elif row["native_id"] is None:
                _confirm_actor(authorize, actor)
                attempted_open = True
                opened = await driver.open(spec)
                native = opened["native_id"] or None
                if opened["state"] != "ready" or native is None:
                    reason = "launch-failed"
        except AdapterError as error:
            reason, detail = error.code, error.detail
        except OSError:
            reason, detail = "launch-failed", "The managed adapter could not check the session."
        if attempted_open and reason is not None:
            attempted_open = False
            abandoned, native = native, None
            await manager._close_opened(driver, spec, abandoned, version)
        async with manager._lock:
            with store.condition, store.write():
                _confirm_actor(authorize, actor)
                _owned(manager, actor, session_id)
                store.run(
                    "UPDATE sessions SET check_passed = ?, tool_version = ?, native_id = ? WHERE id = ?",
                    reason is None,
                    version,
                    native or row["native_id"],
                    session_id,
                )
                target = "ready" if reason is None else "blocked"
                if target != row["state"]:
                    manager.ledger._advance_session(
                        session_id, target, reason=reason, detail=detail
                    )
                elif reason is not None:
                    store.run(
                        "UPDATE sessions SET reason = ?, detail = ?, state_at = ? WHERE id = ?",
                        reason,
                        detail,
                        manager.ledger._now(),
                        session_id,
                    )
                store.inject("ledger_before_commit")
            if native is not None:
                manager._drivers[session_id] = driver
    except BaseException:
        if attempted_open:
            await manager._close_opened(driver, spec, native, version)
        raise
    finally:
        manager._reaping.discard(session_id)


async def _remove(
    manager: SessionManager,
    actor: Principal,
    session_id: str,
    authorize: Callable[[], Principal],
) -> None:
    store = manager.store
    async with manager._lock:
        with store.condition:
            _confirm_actor(authorize, actor)
            row = _owned(manager, actor, session_id)
            if row["state"] == "stopped":
                return
            if row["state"] == "lost" or session_id in manager._reaping:
                raise conflict()
            active = [turn for turn in manager._open_turns() if turn["session"] == session_id]
            for turn in active:
                manager._request_stop(turn, "interrupted")
            manager._reaping.add(session_id)
            session = manager._session(row) if row["native_id"] is not None else None
            driver = manager._driver(_spec(row), row["connector"]) if session is not None else None
    try:
        # A restart in flight would bind a program to the session after its reap.
        await manager._end_restart(session_id)
        # Invalidate the native channel before releasing the durable turn slot.
        await manager._close_native(session_id, driver, session)
        async with manager._lock:
            for turn in active:
                manager._force_end(turn["id"], "interrupted")
            with store.condition, store.write():
                manager.ledger._advance_session(session_id, "stopped")
                queued = store.rows(
                    "SELECT id FROM deliveries WHERE session = ? AND state IN ('pending', 'held', 'queued')",
                    session_id,
                )
                for delivery in queued:
                    manager.ledger._advance_delivery(
                        delivery["id"], "cancelled", attester="manager"
                    )
                store.inject("ledger_before_commit")
            manager._drivers.pop(session_id, None)
    except (AdapterError, OSError, asyncio.TimeoutError) as error:
        raise conflict() from error
    finally:
        manager._reaping.discard(session_id)


async def action(
    manager: SessionManager,
    authorize: Callable[[], Principal],
    session_id: str,
    value: Object,
) -> Object:
    actor = _actor(manager, authorize())
    match value["action"]:
        case "stop-turn":

            def authorize_stop() -> None:
                _confirm_actor(authorize, actor)
                row = _owned(manager, actor, session_id)
                if row["state"] in {"stopped", "lost"} or session_id in manager._reaping:
                    raise conflict()

            if not await manager.stop(session_id, authorize=authorize_stop):
                raise conflict()
        case "remove":
            await _remove(manager, actor, session_id, authorize)
        case "check":
            await _check(manager, actor, session_id, authorize)
        case "set-permissions":
            await _set_level(
                manager, actor, session_id, value["permissions"], authorize, between_turns=False
            )
    return _view(manager, actor, session_id)


async def retry(
    manager: SessionManager,
    authorize: Callable[[], Principal],
    delivery_id: str,
) -> Object:
    actor = _actor(manager, authorize())
    with manager.store.condition:
        old = manager.ledger._delivery(delivery_id)
        _owned(manager, actor, old["session"])
        item = manager.store.row(
            "SELECT message FROM delivery_items WHERE delivery = ? AND ordinal = 1",
            delivery_id,
        )
        if item is None:
            raise conflict()
        message = manager.store.message_row(actor, item["message"])
        if message["sender"] != actor.endpoint_id:
            raise forbidden()
    row = await manager.retry(
        actor, delivery_id, authorize=lambda: _confirm_actor(authorize, actor)
    )
    with manager.store.condition:
        deliveries: list[Object] = views.deliveries(manager.store, actor, message["id"])[
            "deliveries"
        ]
        for delivery in deliveries:
            if delivery["id"] == row["id"]:
                return delivery
    raise missing()


async def decide(
    manager: SessionManager,
    authorize: Callable[[], Principal],
    card_id: str,
    value: Object,
) -> Object:
    actor = _actor(manager, authorize())
    with manager.store.condition:
        pending = manager.ledger._permission(card_id)
        _owned(manager, actor, pending["session"])
        manager.store.access(actor, pending["conversation"])
    row = await manager.decide(
        actor,
        card_id,
        value["decision"],
        remember=value.get("remember", False),
        message=value.get("message"),
        authorize=lambda: _confirm_actor(authorize, actor),
    )
    if row["state"] == "expired":
        raise conflict()
    with manager.store.condition:
        return views.permission_request_view(manager.ledger._permission(card_id))


async def revoke_rule(
    manager: SessionManager,
    authorize: Callable[[], Principal],
    rule_id: str,
) -> Object:
    with manager.store.condition:
        actor = _actor(manager, authorize())
        manager.ledger.revoke_rule(actor, rule_id)
    return {"revoked": True}
