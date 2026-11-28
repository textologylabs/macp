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

from macp import projects
from macp.project_store import (
    ADDRESS,
    ID,
    KEY,
    Actor,
    Json,
    ProjectError,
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
_ROOT_FILES = ("active-agent.json", "migration.json", "seat", "roster", "switches/control.json")
_ROOT_DIRECTORIES = (
    "agent-sessions",
    "messages",
    "state",
    "projects",
    "transactions",
    "handover",
    "legacy",
    "archive",
    "switches",
    "activity",
    "routing",
)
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
    return Store(root, _checkpoint)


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
            raise ProjectError("invalid routing format marker")
        source = value["source"]
        if source == "fresh" and value["actor"] is None:
            return cls("fresh", projects._time(value["at"]), None)
        if source == "2.0" and value["actor"] is not None:
            return cls("2.0", projects._time(value["at"]), Actor.parse(value["actor"]))
        raise ProjectError("routing marker has contradictory source or actor")

    def wire(self) -> bytes:
        return wire(
            {
                "format": "2.1",
                "revision": 1,
                "source": self.source,
                "at": projects._stamp(self.at),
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
        raise ProjectError(f"expected a directory: {name}")
    return sorted(path for path in directory.iterdir() if not path.name.startswith("."))


def _mode(store: Store) -> Mode:
    raw = store.read(CONTROL)
    if raw is not None:
        _Marker.parse(raw)
        return "current"
    if any(store.read(name) is not None for name in _ROOT_FILES):
        return "legacy"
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
        raise ProjectError("drain 2.0 and run routing migrate before registering for 2.1")
    if phase == "empty":
        _publish(store, _Marker("fresh", projects._now(), None))


def _open_threads(store: Store) -> list[str]:
    found = []
    for path in _entries(store, "messages"):
        if not stat.S_ISDIR(path.lstat().st_mode) or not _LEGACY_THREAD.fullmatch(path.name):
            raise ProjectError("unreadable or invalid legacy mailbox entry")
        if not path.name.endswith(".closed"):
            found.append(path.name)
    return found


def _pending_authority(store: Store) -> list[str]:
    scopes = []
    for candidate in _entries(store, "transactions"):
        if not stat.S_ISDIR(candidate.lstat().st_mode):
            raise ProjectError("unsafe authority transaction scope")
        pending = store.path(f"transactions/{candidate.name}/pending")
        if pending.exists():
            scopes.append(candidate.name)
    if store.path("switches/pending").exists():
        scopes.append("legacy-switch")
    return scopes


def _available(macp: Macp, clock: datetime) -> dict[str, Actor]:
    available: dict[str, Actor] = {}
    try:
        records = macp.legacy_records()
    except Exception as error:
        raise ProjectError("could not verify the historical registration inventory") from error
    for _, record in records:
        advertised = match(record.get("macp", "1.0"), r"[0-9]+(?:\.[0-9]+)*")
        version = tuple(map(int, advertised.split(".")))
        if version[0] > 2 or (version[0] == 2 and any(version[1:])):
            raise ProjectError("historical registration advertises a newer protocol")
        if version[0] < 2:
            continue
        actor = projects.Registration.parse(macp.legacy_named(record), record, protocol=advertised)
        if actor.live(clock):
            generation = actor.actor.generation
            if generation in available:
                raise ProjectError("ambiguous generation in the 2.0 registry")
            available[generation] = actor.actor
    return available


def _authority(store: Store, available: dict[str, Actor]) -> tuple[list[Json], list[Json]]:
    live: list[Json] = []
    offered: list[Json] = []
    raw = store.read(projects.ACTIVE)
    if raw is not None:
        projects.Active.parse(raw)
    migration = projects._migration(store)
    if projects._legacy_present(store) and migration is None:
        raise ProjectError("finish the 1.x authority adoption before routing cutover")
    for folder in _entries(store, "projects"):
        if not re.fullmatch(KEY, folder.name) or not stat.S_ISDIR(folder.lstat().st_mode):
            raise ProjectError("invalid legacy project storage")
        key = folder.name
        claims = projects._claims(store, key)
        owner_raw = store.read(projects._ownership_raw_path(key))
        identity_raw = store.read(projects._identity_path(key))
        if identity_raw is None:
            if claims or owner_raw is not None:
                raise ProjectError(f"missing repository identity: {key}")
            continue
        identity = projects.RepoIdentity.parse(load(identity_raw))
        if identity.key != key:
            raise ProjectError(f"contradictory repository identity: {key}")
        if owner_raw is None:
            if claims:
                raise ProjectError(f"repository claims have no ownership record: {key}")
            continue
        state = projects.Ownership.parse(owner_raw, identity)
        for generation, (claim, _) in claims.items():
            if claim.actor.agent != state.owner or claim.revision != state.revision:
                raise ProjectError(f"contradictory repository claim: {key}")
            current = available.get(generation)
            if current is not None and current.same_registration(claim.actor):
                live.append({"project": key, "address": current.address})
        if state.release is not None:
            target = available.get(state.release.incoming.generation)
            if target is not None and target.same_registration(state.release.incoming):
                offered.append({"project": key, "to": target.address})
    return live, offered


def _inventory(macp: Macp, store: Store) -> Json:
    phase = _mode(store)
    result: Json = {
        "mode": phase,
        "revision": int(phase == "current"),
        "open_threads": [],
        "live_claims": [],
        "eligible_releases": [],
        "pending_authority": [],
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
    except (ProjectError, OSError, UnicodeError) as error:
        diagnostics.append(str(error))
    for key, read in (("open_threads", _open_threads), ("pending_authority", _pending_authority)):
        try:
            result[key] = read(store)
        except (ProjectError, OSError, UnicodeError) as error:
            diagnostics.append(str(error))
    try:
        claims, releases = _authority(store, _available(macp, projects._now()))
        result.update(live_claims=claims, eligible_releases=releases)
    except (ProjectError, OSError, UnicodeError) as error:
        diagnostics.append(str(error))
    result["diagnostics"] = diagnostics
    return result


def _migrate(macp: Macp, store: Store, args: argparse.Namespace) -> Json:
    if not args.operator_confirmed or args.expect_revision != 0:
        raise ProjectError("routing migrate requires --expect-revision 0 and --operator-confirmed")
    address = match(args.address, ADDRESS)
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
        raise ProjectError("routing format is already committed")
    record = macp.current_legacy(address, token)
    registration = projects.Registration.parse(
        macp.legacy_named(record), record, protocol=record["macp"]
    )
    actor = Actor(address, registration.actor.generation, registration.actor.liveness)
    if not registration.live(projects._now()):
        raise ProjectError("a live 2.0 operator registration is required")
    status = _inventory(macp, store)
    if status["mode"] != "legacy":
        raise ProjectError("routing migrate requires an existing 2.0 runtime")
    blockers = {
        field: status[field]
        for field in (
            "open_threads",
            "live_claims",
            "eligible_releases",
            "pending_authority",
            "diagnostics",
        )
        if status[field]
    }
    if blockers:
        raise ProjectError("routing drain incomplete: " + json.dumps(blockers, sort_keys=True))
    _publish(store, _Marker("2.0", projects._now(), actor))
    return _inventory(macp, store)


def run(macp: Macp, args: argparse.Namespace) -> int:
    store = _store(macp.root)
    if args.action == "status":
        with projects._read_locked(macp):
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
