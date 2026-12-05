"""MACP 2.1 routing format selection and the drained 2.0 cutover."""

from __future__ import annotations

import argparse
import json
import re
import secrets
import stat
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar

from macp import registry
from macp.storage import (
    ID,
    LEGACY_ADDRESS,
    Actor,
    Json,
    StorageError,
    Store,
    fields,
    load,
    match,
    natural,
    sha,
    wire,
)

if TYPE_CHECKING:
    from macp.cli import Macp

ParserT = TypeVar("ParserT", bound=argparse.ArgumentParser)
Mode = Literal["empty", "legacy", "current"]
CONTROL = "routing/control.json"
_ROOT_DIRECTORIES = ("agent-sessions", "messages", "state", "routing")
_NATIVE_DIRECTORIES = (
    "agent-sessions/2.1",
    "state/2.1",
    "routing/ids",
    "routing/threads",
    "routing/successors",
)
_LEGACY_THREAD = re.compile(
    r"[0-9]{8}T[0-9]{6}Z(?:__(?:claude|codex)(?:[.:][A-Za-z0-9-]+)?"
    r"__(?:claude|codex)(?:[.:][A-Za-z0-9-]+)?__|-(?:claude|codex)(?:\.[A-Z0-9]+)?"
    r"-to-(?:claude|codex)(?:\.[A-Z0-9]+)?-)"
    r"[a-z0-9]+(?:-[a-z0-9]+)*(?:\.closed)?"
)


def _checkpoint(label: str) -> None:
    """Test seam at the two sides of the single committed marker."""


def _store(root: Path) -> Store:
    return Store(root)


@dataclass(frozen=True)
class _Marker:
    source: str
    at: datetime
    actor: Actor | None

    @classmethod
    def parse(cls, raw: bytes) -> _Marker:
        value = load(raw)
        fields(value, {"format", "revision", "source", "at", "actor"})
        if value["format"] != "2.1" or natural(value["revision"]) != 1:
            raise StorageError("invalid routing format marker")
        source = value["source"]
        if source == "fresh" and value["actor"] is None:
            return cls("fresh", registry.parse_timestamp(value["at"]), None)
        if source == "2.0" and value["actor"] is not None:
            actor = Actor.parse(value["actor"])
            match(actor.address, LEGACY_ADDRESS)
            return cls("2.0", registry.parse_timestamp(value["at"]), actor)
        raise StorageError("routing marker has contradictory source or actor")

    def wire(self) -> bytes:
        return wire(
            {
                "format": "2.1",
                "revision": 1,
                "source": self.source,
                "at": registry.timestamp(self.at),
                "actor": asdict(self.actor) if self.actor else None,
            }
        )


def _entries(store: Store, name: str) -> list[Path]:
    directory = store.path(name)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(info.st_mode):
        raise StorageError(f"expected a directory: {name}")
    return sorted(path for path in directory.iterdir() if not path.name.startswith("."))


def _mode(store: Store) -> Mode:
    raw = store.read(CONTROL)
    if raw is not None:
        _Marker.parse(raw)
        return "current"
    return "legacy" if any(_entries(store, name) for name in _ROOT_DIRECTORIES) else "empty"


def mode(root: Path) -> Mode:
    """Inspect the routing format without creating runtime files."""
    return _mode(_store(root))


def _publish(store: Store, marker: _Marker) -> None:
    _checkpoint("before-marker")
    store.install(store.path(CONTROL), marker.wire(), exclusive=True)
    _checkpoint("after-marker")


def bootstrap(root: Path) -> None:
    """Initialize a fresh home while the caller holds the shared registry's writer lock."""
    store = _store(root)
    phase = _mode(store)
    if phase == "legacy":
        raise StorageError("drain 2.0 and run routing migrate before registering for 2.1")
    if phase == "empty":
        _publish(store, _Marker("fresh", registry.now(), None))


def _open_threads(store: Store) -> list[str]:
    found = []
    for path in _entries(store, "messages"):
        if not stat.S_ISDIR(path.lstat().st_mode) or not _LEGACY_THREAD.fullmatch(path.name):
            raise StorageError("unreadable or invalid legacy mailbox entry")
        if not path.name.endswith(".closed"):
            found.append(path.name)
    return found


def _check_legacy_registry(macp: Macp) -> None:
    generations: set[str] = set()
    clock = registry.now()
    try:
        records = macp.legacy_records()
    except Exception as error:
        raise StorageError("could not verify the historical registration inventory") from error
    for _, record in records:
        advertised = match(record.get("macp", "1.0"), r"[0-9]+(?:\.[0-9]+)*")
        version = tuple(map(int, advertised.split(".")))
        if version[0] > 2 or (version[0] == 2 and any(version[1:])):
            raise StorageError("historical registration advertises a newer protocol")
        if version[0] < 2:
            continue
        actor = registry.Registration.parse(macp.legacy_named(record), record, protocol=advertised)
        if actor.live(clock):
            generation = actor.actor.generation
            if generation in generations:
                raise StorageError("ambiguous generation in the 2.0 registry")
            generations.add(generation)


def _inventory(macp: Macp, store: Store) -> Json:
    phase = _mode(store)
    result: Json = {
        "mode": phase,
        "revision": int(phase == "current"),
        "open_threads": [],
        "diagnostics": [],
    }
    if phase != "legacy":
        return result
    diagnostics = []
    try:
        for name in _ROOT_DIRECTORIES:
            store.path(name)
        if any(_entries(store, name) for name in _NATIVE_DIRECTORIES):
            diagnostics.append("uncommitted 2.1 slots or routing records require reconciliation")
    except (StorageError, OSError, UnicodeError) as error:
        diagnostics.append(str(error))
    try:
        result["open_threads"] = _open_threads(store)
    except (StorageError, OSError, UnicodeError) as error:
        diagnostics.append(str(error))
    try:
        _check_legacy_registry(macp)
    except (StorageError, OSError, UnicodeError) as error:
        diagnostics.append(str(error))
    result["diagnostics"] = diagnostics
    return result


def _migrate(macp: Macp, store: Store, args: argparse.Namespace) -> Json:
    if not args.operator_confirmed or args.expect_revision != 0:
        raise StorageError("routing migrate requires --expect-revision 0 and --operator-confirmed")
    address = match(args.address, LEGACY_ADDRESS)
    token = match(args.token, ID)
    existing = store.read(CONTROL)
    if existing is not None:
        prior = _Marker.parse(existing)
        if (
            prior.actor is not None
            and prior.actor.address == address
            and secrets.compare_digest(prior.actor.generation, sha(token.encode()))
        ):
            return _inventory(macp, store)
        raise StorageError("routing format is already committed")
    record = macp.current_legacy(address, token)
    registration = registry.Registration.parse(
        macp.legacy_named(record), record, protocol=record["macp"]
    )
    actor = Actor(address, registration.actor.generation, registration.actor.liveness)
    if not registration.live(registry.now()):
        raise StorageError("a live 2.0 operator registration is required")
    status = _inventory(macp, store)
    if status["mode"] != "legacy":
        raise StorageError("routing migrate requires an existing 2.0 runtime")
    blockers = {field: status[field] for field in ("open_threads", "diagnostics") if status[field]}
    if blockers:
        raise StorageError("routing drain incomplete: " + json.dumps(blockers, sort_keys=True))
    _publish(store, _Marker("2.0", registry.now(), actor))
    return _inventory(macp, store)


def run(macp: Macp, args: argparse.Namespace) -> int:
    store = _store(macp.root)
    if args.action == "status":
        with registry.read_locked(macp):
            status = _inventory(macp, store)
    else:
        store.path("agent-sessions")  # Refuse an unsafe lock directory before acquiring it.
        with macp.locked():
            status = _migrate(macp, store, args)
    print(json.dumps(status, sort_keys=True) if getattr(args, "json", True) else status)
    return 0


def add_commands(commands: argparse._SubParsersAction[ParserT]) -> None:
    routing = commands.add_parser("routing").add_subparsers(dest="action", required=True)
    routing.add_parser("status").add_argument("--json", action="store_true")
    migrate = routing.add_parser("migrate")
    migrate.add_argument("--expect-revision", type=int, required=True)
    migrate.add_argument("--operator-confirmed", action="store_true")
    migrate.add_argument("--as", dest="address", required=True)
    migrate.add_argument("--token", required=True)
