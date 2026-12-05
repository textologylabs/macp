"""Scoped, recoverable disposition of MACP 2.1 conversations."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from macp import registry, routing
from macp.session_ids import AGENT
from macp.storage import (
    ID,
    KEY,
    SESSION_ADDRESS,
    Actor,
    Json,
    StorageError,
    Store,
    fields,
    fsync_dir,
    load,
    match,
    object_value,
    sha,
    text,
    wire,
)

if TYPE_CHECKING:
    from macp.cli import Event, Macp, Record, Thread

ParserT = TypeVar("ParserT", bound=argparse.ArgumentParser)
STAMP = r"[0-9]{8}T[0-9]{6}Z"
TOPIC = r"[a-z0-9]+(?:-[a-z0-9]+)*"
THREAD = rf"({STAMP})__({SESSION_ADDRESS})__({SESSION_ADDRESS}|{AGENT})__({TOPIC})"
STATES = {"live", "idle", "retired", "displaced", "missing"}
ORPHANED = {"retired", "displaced", "missing"}


def _checkpoint(label: str) -> None:
    """Test seam for interruption at a durable thread publication boundary."""


def _thread_parts(name: str) -> tuple[str, str, str]:
    parsed = re.fullmatch(THREAD, name)
    if parsed is None or len(parsed[4]) > 40:
        raise StorageError("expected an open MACP 2.1 thread name")
    return parsed[1], parsed[2], parsed[3]


def _key(name: str) -> str:
    _thread_parts(name)
    return sha(name.encode())


def _pending_path(name: str) -> str:
    return f"transactions/thread-{_key(name)}/pending"


def _disposition_path(name: str) -> str:
    return f"routing/threads/{_key(name)}.json"


def _link_path(name: str) -> str:
    return f"routing/successors/{_key(name)}.json"


@dataclass(frozen=True)
class _Disposition:
    id: str
    operation: str
    actor: Actor
    thread: str
    history: str
    project: str | None
    unavailable: tuple[str, ...]
    successor: str | None

    @classmethod
    def parse(cls, raw: bytes, name: str) -> _Disposition:
        data = load(raw)
        fields(
            data,
            {
                "id",
                "operation",
                "actor",
                "thread",
                "history",
                "project",
                "unavailable",
                "reason",
                "successor",
            },
        )
        _, origin, target = _thread_parts(name)
        actor = Actor.parse(data["actor"])
        match(actor.address, SESSION_ADDRESS)
        if (
            data["thread"] != name
            or actor.agent not in {_agent(origin), _agent(target)}
            or not isinstance(data["unavailable"], list)
        ):
            raise StorageError("disposition contradicts its former thread")
        unavailable = tuple(match(address, SESSION_ADDRESS) for address in data["unavailable"])
        if (
            len(unavailable) not in (1, 2)
            or len(set(unavailable)) != len(unavailable)
            or any(
                address not in {origin, target} and _agent(address) != target
                for address in unavailable
            )
        ):
            raise StorageError("disposition has invalid unavailable endpoints")
        identifier = match(data["id"], ID)
        operation = match(data["operation"], r"orphan-close|successor")
        successor = None
        if operation == "successor":
            successor = text(data["successor"])
            _, sender, recipient = _thread_parts(successor)
            if (
                data["reason"] is not None
                or len(unavailable) != 1
                or successor == name
                or not successor.endswith(f"__successor-{identifier[:20]}")
                or sender != actor.address
                or (sender not in {origin, target} and actor.agent != target)
                or recipient in {sender, unavailable[0]}
                or ":" not in recipient
                or actor.address in unavailable
                or _agent(recipient) != _agent(unavailable[0])
            ):
                raise StorageError("disposition has an incompatible successor")
        elif data["successor"] is not None or not text(data["reason"]).strip():
            raise StorageError("disposition has invalid closure evidence")
        return cls(
            identifier,
            operation,
            actor,
            name,
            match(data["history"], KEY),
            None if data["project"] is None else match(data["project"], KEY),
            unavailable,
            successor,
        )

    def public(self) -> Json:
        return {
            "id": self.id,
            "operation": self.operation,
            "thread": self.thread,
            "history": self.history,
            "project": self.project,
            "unavailable": list(self.unavailable),
            "successor": self.successor,
        }


def blocks_thread(root: Path, name: str) -> bool:
    """Hold former threads and unfinished successor publication out of ordinary routing."""
    name = name.removesuffix(".closed")
    if re.fullmatch(THREAD, name) is None:
        return False
    store = Store(root)
    if store.path(_pending_path(name)).exists() or store.read(_disposition_path(name)) is not None:
        return True
    raw = store.read(_link_path(name))
    if raw is None:
        return False
    link = load(raw)
    fields(link, {"former", "successor", "transaction"})
    former = text(link["former"])
    if link["successor"] != name or former == name:
        raise StorageError("successor link contradicts its route")
    if store.path(_pending_path(former)).exists():
        return True
    disposition = _Disposition.parse(store.require(_disposition_path(former)), former)
    if disposition.id != match(link["transaction"], ID) or disposition.successor != name:
        raise StorageError("successor link has no committed former disposition")
    return False


def _state(macp: Macp, address: str) -> str:
    state = macp.route_status(address)
    if state not in STATES:
        raise StorageError("unknown named route status")
    return state


def _participants(macp: Macp, thread: Thread) -> dict[str, Json]:
    first: Json = {"address": thread.origin, "state": _state(macp, thread.origin)}
    claimant = thread.claim() if ":" not in thread.target else None
    if claimant is not None and (
        thread.claim_epoch() is None or _agent(claimant[0]) != thread.target
    ):
        raise StorageError("thread has incompatible 2.1 claim evidence")
    target = thread.target if claimant is None else claimant[0]
    second: Json = {
        "address": target,
        "state": _state(macp, target) if ":" in target else "unclaimed",
    }
    return {"initiator": first, "recipient": second}


def events(macp: Macp, record: Record, thread: Thread) -> list[Event]:
    """Report idle or orphaned peers in a caller's authenticated conversation."""
    if (
        thread.closed
        or thread.legacy
        or thread.seat_addressed
        or blocks_thread(macp.root, thread.path.name)
    ):
        return []
    if thread.protocol() != "2.1":
        return []
    address = macp.named(record)
    peers = _participants(macp, thread)
    claimant = thread.claim() if ":" not in thread.target else None
    if address == thread.origin:
        side = "recipient"
    elif address == thread.target or (
        claimant is not None
        and claimant[0] == address
        and claimant[1] == sha(record["token"].encode())
        and thread.claim_epoch() == int(record.get("liveness", "1"))
    ):
        side = "initiator"
    else:
        return []
    peer = peers[side]
    state = text(peer["state"])
    if state not in ORPHANED | {"idle"}:
        return []
    counterpart = text(peer["address"])
    observed = macp.find_registration(counterpart) if state == "idle" else None
    epoch = (
        sha((observed[1]["token"] + ":" + observed[1].get("liveness", "1")).encode())
        if observed is not None
        else state
    )
    kind = "thread-idle" if state == "idle" else "orphaned"
    return [
        {
            "event": kind,
            "id": f"{thread.path.name}/{side}/{kind}/{epoch}",
            "thread": thread.path.name,
            "side": side,
            "address": counterpart,
            "state": state,
        }
    ]


def _history(store: Store, name: str) -> dict[str, str]:
    _thread_parts(name)
    if store.path(f"messages/{name}.closed").exists():
        raise StorageError("thread history has a closed counterpart")
    directory = store.path(f"messages/{name}")
    if not directory.is_dir():
        raise StorageError("original thread history is missing")
    files = {}
    for item in sorted(directory.iterdir()):
        if item.name.startswith("."):
            continue
        if item.name != "claimed-by" and not item.name.endswith(".md"):
            raise StorageError("unexpected file in thread history")
        files[item.name] = sha(store.require(f"messages/{name}/{item.name}"))
    return files


def _digest(name: str, history: dict[str, str]) -> str:
    return sha(wire({"thread": name, "files": history}))


def _blob(data: bytes | None) -> Json | None:
    if data is None:
        return None
    return {"base64": base64.b64encode(data).decode("ascii"), "sha256": sha(data)}


def _unblob(value: object) -> bytes | None:
    if value is None:
        return None
    data = object_value(value)
    fields(data, {"base64", "sha256"})
    try:
        decoded = base64.b64decode(text(data["base64"]), validate=True)
    except (ValueError, binascii.Error) as error:
        raise StorageError("invalid staged bytes") from error
    if sha(decoded) != match(data["sha256"], KEY):
        raise StorageError("staged bytes do not match their digest")
    return decoded


@dataclass(frozen=True)
class _Opening:
    thread: str
    data: bytes

    @property
    def filename(self) -> str:
        stamp, author, _ = _thread_parts(self.thread)
        return f"{stamp}__{author}__1.md"

    @classmethod
    def parse(cls, value: object, actor: Actor, project: str | None) -> _Opening:
        data = object_value(value)
        fields(data, {"thread", "bytes"})
        thread = text(data["thread"])
        _, sender, recipient = _thread_parts(thread)
        payload = _unblob(data["bytes"])
        if payload is None or sender != actor.address or ":" not in recipient:
            raise StorageError("successor opening contradicts its participants")
        headers, separator, body = payload.decode().partition("\n\n")
        values: dict[str, str] = {}
        for line in headers.splitlines():
            key, divider, value = line.partition(": ")
            if not divider or key in values:
                raise StorageError("malformed staged successor header")
            values[key] = value
        # A staged 2.1 successor may carry its former thread's Project header.
        # Current successors start an unscoped conversation.
        if (
            not separator
            or not body.strip()
            or ("Project" in values and values["Project"] != project)
            or any(
                values.get(key) != item
                for key, item in (
                    ("From", sender),
                    ("To", recipient),
                    ("Re", "—"),
                    ("MACP", "2.1"),
                    ("Type", "request"),
                    ("Complete", "true"),
                )
            )
        ):
            raise StorageError("staged successor opening contradicts its thread")
        return cls(thread, payload)


@dataclass(frozen=True)
class _Journal:
    id: str
    operation: str
    actor: Actor
    thread: str
    history: dict[str, str]
    project: str | None
    unavailable: tuple[str, ...]
    reason: str | None
    opening: _Opening | None

    @classmethod
    def parse(cls, raw: bytes, name: str) -> _Journal:
        data = load(raw)
        fields(
            data,
            {
                "id",
                "operation",
                "actor",
                "thread",
                "history",
                "project",
                "unavailable",
                "reason",
                "opening",
            },
        )
        actor = Actor.parse(data["actor"])
        match(actor.address, SESSION_ADDRESS)
        project = None if data["project"] is None else match(data["project"], KEY)
        operation = match(data["operation"], r"orphan-close|successor")
        if data["thread"] != name or not isinstance(data["unavailable"], list):
            raise StorageError("thread journal has a different scope or malformed endpoints")
        history = {key: match(value, KEY) for key, value in object_value(data["history"]).items()}
        if not history or any("/" in key or key.startswith(".") for key in history):
            raise StorageError("invalid staged thread preimages")
        unavailable = tuple(match(address, SESSION_ADDRESS) for address in data["unavailable"])
        opening = (
            None if data["opening"] is None else _Opening.parse(data["opening"], actor, project)
        )
        reason = None if data["reason"] is None else text(data["reason"])
        if not unavailable or len(set(unavailable)) != len(unavailable):
            raise StorageError("thread journal lacks exact unavailable endpoints")
        if operation == "successor" and (
            opening is None or opening.thread == name or len(unavailable) != 1 or reason is not None
        ):
            raise StorageError("invalid staged successor disposition")
        if operation == "orphan-close" and (
            opening is not None or reason is None or not reason.strip()
        ):
            raise StorageError("invalid staged archive disposition")
        journal = cls(
            match(data["id"], ID),
            operation,
            actor,
            name,
            history,
            project,
            unavailable,
            reason,
            opening,
        )
        _Disposition.parse(journal.disposition(), name)
        return journal

    def wire(self) -> bytes:
        opening = (
            None
            if self.opening is None
            else {"thread": self.opening.thread, "bytes": _blob(self.opening.data)}
        )
        return wire(
            {
                "id": self.id,
                "operation": self.operation,
                "actor": asdict(self.actor),
                "thread": self.thread,
                "history": self.history,
                "project": self.project,
                "unavailable": self.unavailable,
                "reason": self.reason,
                "opening": opening,
            }
        )

    def disposition(self) -> bytes:
        return wire(
            {
                "id": self.id,
                "operation": self.operation,
                "actor": asdict(self.actor),
                "thread": self.thread,
                "history": _digest(self.thread, self.history),
                "project": self.project,
                "unavailable": self.unavailable,
                "reason": self.reason,
                "successor": self.opening.thread if self.opening else None,
            }
        )

    def link(self) -> bytes:
        assert self.opening is not None
        return wire(
            {"former": self.thread, "successor": self.opening.thread, "transaction": self.id}
        )


def _pending(store: Store, name: str) -> _Journal | None:
    relative = _pending_path(name)
    pending = store.path(relative)
    if not pending.exists():
        return None
    if not pending.is_dir():
        raise StorageError("thread pending journal is not a directory")
    return _Journal.parse(store.require(f"{relative}/manifest.json"), name)


def _verify_opening(store: Store, opening: _Opening) -> bool:
    path = store.path(f"messages/{opening.thread}")
    if store.path(f"messages/{opening.thread}.closed").exists():
        raise StorageError("unexpected successor route already closed")
    if not path.exists():
        return False
    if not path.is_dir() or sorted(item.name for item in path.iterdir()) != [opening.filename]:
        raise StorageError("unexpected successor thread state")
    if store.require(f"messages/{opening.thread}/{opening.filename}") != opening.data:
        raise StorageError("unexpected successor opening bytes")
    return True


def _apply(store: Store, journal: _Journal) -> None:
    if _history(store, journal.thread) != journal.history:
        raise StorageError("unexpected third state in original thread history")
    destination = _disposition_path(journal.thread)
    current = store.read(destination)
    if current is not None and current != journal.disposition():
        raise StorageError("unexpected third state in thread disposition")
    opening = journal.opening
    published = False
    if opening is not None:
        link = _link_path(opening.thread)
        prior = store.read(link)
        if (prior is not None and prior != journal.link()) or store.read(
            _disposition_path(opening.thread)
        ) is not None:
            raise StorageError("unexpected third state in successor routing")
        published = _verify_opening(store, opening)
        if published and (prior is None or current is None):
            raise StorageError("successor appeared before its disposition and link")
        if prior is None:
            store.install(store.path(link), journal.link(), exclusive=True)
            _checkpoint("after-link")
    if current is None:
        store.install(store.path(destination), journal.disposition(), exclusive=True)
        _checkpoint("after-disposition")
    if opening is not None and not published:
        box = store.path("messages")
        with tempfile.TemporaryDirectory(prefix=".macp-", dir=box) as stage:
            directory = Path(stage) / "thread"
            store.install(directory / opening.filename, opening.data, exclusive=True)
            directory.rename(store.path(f"messages/{opening.thread}"))
            fsync_dir(box)
        _checkpoint("after-successor")
    _checkpoint("before-clear")
    pending = store.path(_pending_path(journal.thread))
    with tempfile.TemporaryDirectory(prefix=".macp-retired-", dir=pending.parent) as retired:
        pending.rename(Path(retired) / "record")
        fsync_dir(pending.parent)
        _checkpoint("after-clear")


def _prepare(store: Store, journal: _Journal) -> None:
    # Validate the serialized form before making it the source of recovery authority.
    payload = journal.wire()
    _Journal.parse(payload, journal.thread)
    pending = store.path(_pending_path(journal.thread))
    store.mkdir(pending.parent)
    _checkpoint("before-prepare")
    with tempfile.TemporaryDirectory(prefix=".macp-prepared-", dir=pending.parent) as stage:
        directory = Path(stage) / "journal"
        store.install(directory / "manifest.json", payload, exclusive=True)
        if pending.exists():
            raise StorageError("thread already has a pending disposition")
        directory.rename(pending)
        fsync_dir(pending.parent)
    _checkpoint("after-prepare")
    _apply(store, journal)


def _agent(address: str) -> str:
    return address.split(":", 1)[0]


@dataclass
class _View:
    name: str
    thread: Thread
    scope: str | None
    participants: dict[str, Json]
    history: dict[str, str]
    closing: bool

    @classmethod
    def read(cls, macp: Macp, store: Store, name: str, actor: Actor) -> _View:
        _, origin, target = _thread_parts(name)
        if actor.agent not in {_agent(origin), _agent(target)}:
            raise StorageError("thread does not belong to this registration's agent")
        thread = macp.thread(name)
        messages = thread.modern_messages()
        history = _history(store, name)
        if {item.name for item in messages} != set(history) - {"claimed-by"} or any(
            item.issue or item.macp != "2.1" for item in messages
        ):
            raise StorageError("unverified message in the thread history")
        if ":" in target and "claimed-by" in history:
            raise StorageError("named thread has a contradictory mail claim")
        return cls(
            name,
            thread,
            thread.project(messages),
            _participants(macp, thread),
            history,
            any(item.sender == origin and item.is_reply("close") for item in messages),
        )

    def disposition(self, store: Store) -> _Disposition | None:
        raw = store.read(_disposition_path(self.name))
        if raw is None:
            return None
        saved = _Disposition.parse(raw, self.name)
        addresses = {item["address"] for item in self.participants.values()}
        if (
            saved.history != _digest(self.name, self.history)
            or saved.project != self.scope
            or not set(saved.unavailable) <= addresses
            or (saved.successor is not None and saved.actor.address not in addresses)
        ):
            raise StorageError("disposition contradicts its former history or participants")
        if saved.successor is not None:
            link = load(store.require(_link_path(saved.successor)))
            if link != {"former": self.name, "successor": saved.successor, "transaction": saved.id}:
                raise StorageError("disposition has no matching successor link")
        return saved

    def public(self, store: Store) -> Json:
        pending = _pending(store, self.name)
        disposed = self.disposition(store)
        return {
            "thread": self.name,
            "project": self.scope,
            "history": _digest(self.name, self.history),
            "participants": self.participants,
            "pending": {"id": pending.id, "operation": pending.operation} if pending else None,
            "disposition": disposed.public() if disposed is not None else None,
        }

    def unavailable(self, abandoned: str | None) -> list[str]:
        affected = []
        if abandoned is not None:
            match(abandoned, SESSION_ADDRESS)
            if not any(
                participant["address"] == abandoned and participant["state"] == "idle"
                for participant in self.participants.values()
            ):
                raise StorageError("--abandoned-id must identify the exact idle thread participant")
        for participant in self.participants.values():
            address = text(participant["address"])
            if participant["state"] in ORPHANED or address == abandoned:
                affected.append(address)
        if not affected:
            raise StorageError("no orphaned endpoint; an idle endpoint requires --abandoned-id")
        return sorted(set(affected))

    def survives(self, actor: Actor) -> bool:
        if actor.address == self.thread.origin:
            return self.participants["initiator"]["state"] == "live"
        if actor.address == self.thread.target:
            return self.participants["recipient"]["state"] == "live"
        claim = self.thread.claim() if ":" not in self.thread.target else None
        return (
            claim is not None
            and claim[:2] == (actor.address, actor.generation)
            and self.thread.claim_epoch() == actor.liveness
        )


def _open_successor(
    macp: Macp,
    store: Store,
    args: argparse.Namespace,
    view: _View,
    actor: Actor,
    affected: list[str],
    identifier: str,
    body: str,
) -> _Opening:
    if len(affected) != 1 or not view.survives(actor) or actor.address in affected:
        raise StorageError(
            "successor requires one unavailable endpoint and the exact surviving participant"
        )
    target = match(args.to, SESSION_ADDRESS)
    if (
        target in {actor.address, affected[0]}
        or _agent(target) != _agent(affected[0])
        or _state(macp, target) != "live"
    ):
        raise StorageError(
            "successor requires a different live ID of the unavailable participant's agent"
        )
    now = registry.now()
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    name = f"{stamp}__{actor.address}__{target}__successor-{identifier[:20]}"
    payload = macp.format_message(
        now,
        actor.address,
        target,
        "—",
        "request",
        body,
        sender_title=macp.title_of(actor.address),
        recipient_title=macp.title_of(target),
    ).encode()
    opening = _Opening(name, payload)
    if (
        _verify_opening(store, opening)
        or blocks_thread(macp.root, name)
        or store.read(_link_path(name)) is not None
    ):
        raise StorageError("successor route already exists")
    return opening


def _recover(store: Store, view: _View, args: argparse.Namespace, actor: Actor) -> None:
    identifier = match(args.transaction, ID)
    pending = _pending(store, view.name)
    if pending is None:
        saved = view.disposition(store)
        if (
            saved is not None
            and saved.id == identifier
            and saved.actor.address == actor.address
            and saved.actor.same_registration(actor)
        ):
            return
        raise StorageError("no matching thread disposition to recover")
    if pending.id != identifier or not pending.actor.same_registration(actor):
        raise StorageError("thread recovery requires the exact recorded transaction and actor")
    if pending.project != view.scope:
        raise StorageError("pending disposition project scope changed")
    addresses = {item["address"] for item in view.participants.values()}
    if not set(pending.unavailable) <= addresses:
        raise StorageError("pending disposition endpoints changed")
    if pending.opening is not None:
        _, _, destination = _thread_parts(pending.opening.thread)
        if (
            not view.survives(actor)
            or _agent(destination) != _agent(pending.unavailable[0])
            or destination in {*pending.unavailable, actor.address}
        ):
            raise StorageError(
                "pending successor actor or destination contradicts the former participants"
            )
    _apply(store, pending)


def _mutate(
    macp: Macp,
    store: Store,
    args: argparse.Namespace,
    view: _View,
    actor: Actor,
    payload: str,
) -> None:
    if view.closing:
        raise StorageError("complete the existing thread closure before acting on it")
    if blocks_thread(macp.root, view.name):
        raise StorageError("thread is disposed or awaits exact recovery")
    if match(args.expect_history, KEY) != _digest(view.name, view.history):
        raise StorageError("thread history changed; inspect its current digest")
    affected = view.unavailable(args.abandoned_id)
    if not payload.strip():
        raise StorageError("a nonempty disposition reason or successor request is required")
    if any(token in payload for _, row in macp.records() if (token := row.get("token"))):
        raise StorageError("disposition input contains a registration credential")
    identifier = uuid.uuid4().hex
    opening = None
    reason: str | None = payload
    if args.action == "successor":
        opening = _open_successor(macp, store, args, view, actor, affected, identifier, payload)
        reason = None
    _prepare(
        store,
        _Journal(
            identifier,
            args.action,
            actor,
            view.name,
            view.history,
            view.scope,
            tuple(affected),
            reason,
            opening,
        ),
    )


def run(macp: Macp, args: argparse.Namespace) -> int:
    if routing.mode(macp.root) != "current":
        raise StorageError("thread dispositions require an initialized MACP 2.1 home")
    store = Store(macp.root)
    name = text(args.thread)
    if args.action == "orphan-status":
        with registry.read_locked(macp):
            actor = macp.thread_actor(args.address, args.token)
            result = _View.read(macp, store, name, actor).public(store)
    else:
        if not args.operator_confirmed:
            raise StorageError("thread disposition requires --operator-confirmed")
        payload = ""
        if args.action != "recover":
            payload = Path(
                args.reason_file if args.action == "orphan-close" else args.body_file
            ).read_text()
        store.path("agent-sessions")
        with macp.locked():
            actor = macp.thread_actor(args.address, args.token)
            view = _View.read(macp, store, name, actor)
            if args.action == "recover":
                _recover(store, view, args, actor)
            else:
                _mutate(macp, store, args, view, actor, payload)
            result = view.public(store)
    print(json.dumps(result, sort_keys=True) if getattr(args, "json", True) else result)
    return 0


def add_commands(commands: argparse._SubParsersAction[ParserT]) -> None:
    group = commands.add_parser("thread").add_subparsers(dest="action", required=True)

    def command(name: str) -> ParserT:
        parser = group.add_parser(name)
        parser.add_argument("thread")
        parser.add_argument("--as", dest="address", required=True)
        parser.add_argument("--token", required=True)
        return parser

    command("orphan-status").add_argument("--json", action="store_true")
    closed = command("orphan-close")
    successor = command("successor")
    for parser in (closed, successor):
        parser.add_argument("--operator-confirmed", action="store_true")
        parser.add_argument("--expect-history", required=True)
        parser.add_argument("--abandoned-id")
    closed.add_argument("--reason-file", required=True)
    successor.add_argument("--body-file", required=True)
    successor.add_argument("--to", required=True)
    recover = command("recover")
    recover.add_argument("--operator-confirmed", action="store_true")
    recover.add_argument("--transaction", required=True)
