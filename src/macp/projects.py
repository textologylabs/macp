"""MACP 2.0 active agent, repository ownership, and scoped work claims."""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import os
import re
import struct
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from macp import PROTOCOL_VERSION
from macp.legacy import legacy_snapshot
from macp.project_store import (
    ADDRESS,
    ID,
    KEY,
    Actor,
    Change,
    Journal,
    Json,
    ProjectError,
    Store,
    fields,
    load,
    match,
    natural,
    object_value,
    sha,
    text,
    wire,
)

if TYPE_CHECKING:
    from macp.cli import Event, Macp, Record

ParserT = TypeVar("ParserT", bound=argparse.ArgumentParser)
AGENT = r"(?:claude|codex)"
UTC = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
PRECISE_UTC = UTC.removesuffix("Z") + r"(?:\.\d{1,6})?Z"
LIVE_FOR = timedelta(hours=1)
ACTIVE = "active-agent.json"
MIGRATION = "migration.json"


def _checkpoint(label: str) -> None:
    """Test seam after a durable transaction publication step."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _time(value: object, *, whole: bool = False) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(UTC if whole else PRECISE_UTC, value):
        raise ProjectError("expected a canonical UTC timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise ProjectError("invalid UTC timestamp") from error


@lru_cache(maxsize=1)
def _libc() -> ctypes.CDLL:
    return ctypes.CDLL(None)


def _birth_ns(path: Path, info: os.stat_result) -> int | None:
    native_ns = getattr(info, "st_birthtime_ns", None)
    if isinstance(native_ns, int):
        return native_ns
    native = getattr(info, "st_birthtime", None)
    if isinstance(native, float):
        return int(native * 1_000_000_000)
    if sys.platform != "linux":
        return None

    # statx has a fixed 256-byte layout. Request birth time and verify device/inode.
    statx = getattr(_libc(), "statx", None)
    if statx is None:
        return None
    statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
    statx.restype = ctypes.c_int
    raw = ctypes.create_string_buffer(256)
    if statx(-100, os.fsencode(path), 0, 0x900, raw) != 0:
        return None
    flags = struct.unpack_from("=I", raw)[0]
    inode = struct.unpack_from("=Q", raw, 32)[0]
    seconds: int
    nanoseconds: int
    seconds, nanoseconds = struct.unpack_from("=qI", raw, 80)
    major, minor = struct.unpack_from("=2I", raw, 136)
    if flags & 0x900 != 0x900 or (os.makedev(major, minor), inode) != (info.st_dev, info.st_ino):
        return None
    return seconds * 1_000_000_000 + nanoseconds


def _key(common: Path) -> str:
    return sha(os.fsencode(common))


@dataclass(frozen=True)
class RepoIdentity:
    key: str
    common_dir: Path
    device: int
    inode: int
    birth_ns: int | None
    selected: Path | None = None
    selected_dir: Path | None = None

    @classmethod
    def parse(cls, value: object) -> RepoIdentity:
        data = object_value(value)
        fields(data, {"key", "common_dir", "device", "inode", "birth_ns"})
        common = Path(text(data["common_dir"]))
        if not common.is_absolute() or data["key"] != _key(common):
            raise ProjectError("invalid repository identity")
        return cls(
            _key(common),
            common,
            natural(data["device"]),
            natural(data["inode"]),
            None if data["birth_ns"] is None else natural(data["birth_ns"]),
        )

    def wire(self) -> Json:
        return {
            "key": self.key,
            "common_dir": str(self.common_dir),
            "device": self.device,
            "inode": self.inode,
            "birth_ns": self.birth_ns,
        }

    def verify(self) -> None:
        if self.selected is not None and self.selected.resolve(strict=True) != self.selected_dir:
            raise ProjectError("selected Git directory changed during ownership check")
        if self.common_dir.resolve(strict=True) != self.common_dir or not self.common_dir.is_dir():
            raise ProjectError("Git common directory identity changed")
        info = self.common_dir.stat()
        if self.file_id != (info.st_dev, info.st_ino):
            raise ProjectError("Git common directory identity changed")

    @property
    def file_id(self) -> tuple[int, int]:
        return self.device, self.inode


def resolve_project(path: Path) -> RepoIdentity | None:
    """Discover Git ownership scope from a physical directory outside the MACP lock."""
    selected = path.expanduser().absolute()
    directory = selected.resolve(strict=True)
    if not directory.is_dir():
        raise ProjectError("project selection must be a directory")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(directory),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            env=environment,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProjectError("could not run Git repository discovery") from error
    if result.returncode:
        if result.stderr.startswith(b"fatal: not a git repository"):
            return None
        raise ProjectError("Git could not establish repository identity at the selected directory")
    common = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
    if not common.is_absolute():
        raise ProjectError("Git did not report an absolute common directory")
    common = common.resolve(strict=True)
    if not common.is_dir():
        raise ProjectError("Git common directory is unavailable")
    info = common.stat()
    return RepoIdentity(
        _key(common), common, info.st_dev, info.st_ino, _birth_ns(common, info), selected, directory
    )


@dataclass(frozen=True)
class Registration:
    actor: Actor
    started: datetime
    scanned: datetime
    ended: bool
    current_protocol: bool

    @classmethod
    def parse(cls, address: str, record: Record) -> Registration:
        try:
            token = match(record.get("token"), ID)
            liveness = int(match(record.get("liveness", "1"), r"[1-9][0-9]*"))
            started, scanned = _time(record.get("started")), _time(record.get("last-scan"))
            ended = record.get("host-ended")
            if ended is not None:
                _time(ended)
            if scanned < started or record.get("test-only", "false") not in {"true", "false"}:
                raise ProjectError("contradictory registration timestamps or role")
            current = record.get("macp") == PROTOCOL_VERSION and record.get("test-only") != "true"
            return cls(
                Actor(address, sha(token.encode()), liveness),
                started,
                scanned,
                ended is not None,
                current,
            )
        except (ProjectError, ValueError) as error:
            raise ProjectError(f"malformed registration evidence: {address}") from error

    def live(self, clock: datetime) -> bool:
        return self.current_protocol and not self.ended and self.scanned >= clock - LIVE_FOR


def _registration(macp: Macp, address: str) -> Registration | None:
    try:
        found = macp.find_registration(address)
        if found is None:
            return None
        _, record = found
        primary = macp.named(record)
    except Exception as error:
        raise ProjectError(f"malformed registration evidence: {address}") from error
    return Registration.parse(primary, record)


def _actor_registration(macp: Macp, actor: Actor) -> Registration | None:
    registered = _registration(macp, actor.address)
    if registered is not None and registered.actor.same_generation(actor):
        return registered
    candidates = [
        entry
        for _, entry in macp.records()
        if entry.get("agent") == actor.agent
        and sha(entry.get("token", "").encode()) == actor.generation
    ]
    if len(candidates) > 1:
        raise ProjectError(f"ambiguous registration generation: {actor.address}")
    if not candidates:
        return None
    return Registration.parse(macp.named(candidates[0]), candidates[0])


def _actor(macp: Macp, args: argparse.Namespace) -> tuple[Actor, Record]:
    address = match(args.address, ADDRESS)
    record = macp.current(address, args.token)
    registration = Registration.parse(macp.named(record), record)
    if not registration.live(_now()):
        raise ProjectError(f"a current, live 2.0 registration is required: {address}")
    return registration.actor, record


@contextmanager
def _read_locked(macp: Macp) -> Iterator[None]:
    if macp.root.is_symlink() or macp.registry.is_symlink():
        raise ProjectError("symlinked MACP runtime or registry")
    if not macp.registry.exists():
        yield
        return
    descriptor = os.open(macp.registry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


def _store(macp: Macp) -> Store:
    return Store(macp.root, _checkpoint)


def _identity_path(key: str) -> str:
    return f"projects/{match(key, KEY)}/identity.json"


def _same_repo(first: RepoIdentity, second: RepoIdentity) -> bool:
    return (
        first.key == second.key
        and first.file_id == second.file_id
        and (first.birth_ns is None or second.birth_ns is None or first.birth_ns == second.birth_ns)
    )


def _project_dirs(store: Store) -> Iterator[Path]:
    directory = store.path("projects")
    if directory.exists() and not directory.is_dir():
        raise ProjectError("projects path is not a directory")
    if directory.is_dir():
        yield from (path for path in sorted(directory.iterdir()) if re.fullmatch(KEY, path.name))


def _known_identity(store: Store, identity: RepoIdentity) -> bytes | None:
    identity.verify()
    raw = store.read(_identity_path(identity.key))
    if raw is not None:
        recorded = RepoIdentity.parse(load(raw))
        if not _same_repo(recorded, identity):
            raise ProjectError(
                "recorded repository identity changed; operator reconciliation required"
            )
        return raw
    for candidate in _project_dirs(store):
        if candidate.name == identity.key:
            continue
        try:
            old = RepoIdentity.parse(load(store.require(_identity_path(candidate.name))))
        except (ProjectError, OSError, UnicodeError):
            continue
        if old.file_id == identity.file_id and (
            old.birth_ns is None or identity.birth_ns is None or old.birth_ns == identity.birth_ns
        ):
            raise ProjectError(
                "repository moved from its recorded path; operator reconciliation required"
            )
    return None


def prepare_project(macp: Macp, identity: RepoIdentity) -> None:
    """Persist the identity of a linked conversation without creating an owner."""
    store = _store(macp)
    if _known_identity(store, identity) is None:
        if store.pending(f"repo-{identity.key}") is not None:
            raise ProjectError("repository identity awaits transaction recovery")
        store.install(
            store.path(_identity_path(identity.key)), wire(identity.wire()), exclusive=True
        )


@dataclass(frozen=True)
class Activity:
    actor: Actor
    at: datetime
    started: datetime

    @classmethod
    def parse(cls, raw: bytes, generation: str) -> Activity:
        data = load(raw)
        fields(data, {"actor", "at", "started"})
        item = cls(Actor.parse(data["actor"]), _time(data["at"]), _time(data["started"]))
        if item.actor.generation != generation or item.at < item.started:
            raise ProjectError("contradictory repository activity evidence")
        return item

    def wire(self) -> bytes:
        return wire(
            {"actor": asdict(self.actor), "at": _stamp(self.at), "started": _stamp(self.started)}
        )


def _entries(
    store: Store, key: str, kind: str, identifier: str = KEY
) -> Iterator[tuple[str, bytes]]:
    prefix = f"projects/{key}/{kind}"
    directory = store.path(prefix)
    if not directory.exists():
        return
    if not directory.is_dir():
        raise ProjectError(f"repository {kind} path is not a directory")
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        if not re.fullmatch(rf"{identifier}\.json", path.name):
            raise ProjectError(f"malformed repository {kind} filename")
        yield path.stem, store.require(f"{prefix}/{path.name}")


def _activities(store: Store, key: str) -> list[Activity]:
    output = []
    for generation, raw in _entries(store, key, "activity"):
        try:
            output.append(Activity.parse(raw, generation))
        except ProjectError as error:
            raise ProjectError(f"malformed repository activity file: {generation}.json") from error
    return output


def _record_activity(store: Store, record: Registration, key: str) -> None:
    generation = record.actor.generation
    name = f"projects/{match(key, KEY)}/activity/{generation}.json"
    previous = store.read(name)
    clock = max(_now(), record.started)
    if previous is not None:
        saved = Activity.parse(previous, generation)
        if saved.started != record.started or saved.actor.agent != record.actor.agent:
            raise ProjectError("repository activity disagrees with the registration generation")
        clock = max(clock, saved.at)
    data = Activity(record.actor, clock, record.started).wire()
    if data != previous:
        store.install(store.path(name), data, exclusive=previous is None)


def record_activity(macp: Macp, record: Record, key: str) -> None:
    """Record a repository-linked MACP write intent while the registry lock is held."""
    store = _store(macp)
    identity = RepoIdentity.parse(load(store.require(_identity_path(key))))
    if identity.key != key:
        raise ProjectError("linked thread's repository identity disagrees with its key")
    registration = Registration.parse(macp.named(record), record)
    _record_activity(store, registration, key)


@dataclass(frozen=True)
class Commit:
    id: str
    intent: str
    actor: Actor
    operation: str
    expected: int

    @classmethod
    def parse(cls, value: object) -> Commit:
        data = object_value(value)
        fields(data, {"id", "intent", "actor", "operation", "expected"})
        return cls(
            match(data["id"], ID),
            match(data["intent"], KEY),
            Actor.parse(data["actor"]),
            text(data["operation"]),
            natural(data["expected"]),
        )

    @classmethod
    def new(cls, args: argparse.Namespace, actor: Actor, expected: int) -> Commit:
        controls = {
            k: v
            for k, v in vars(args).items()
            if k not in {"address", "token", "expect_revision", "project"}
        }
        return cls(uuid.uuid4().hex, sha(wire(controls)), actor, args.action, expected)

    def journal(self, scope: str, revision: int, changes: list[Change]) -> Journal:
        return Journal(
            self.id,
            scope,
            self.operation,
            self.actor,
            self.expected,
            revision,
            self.intent,
            changes,
        )

    def retries(self, attempted: Commit) -> bool:
        return self.actor.same_registration(attempted.actor) and (
            self.operation,
            self.intent,
            self.expected,
        ) == (
            attempted.operation,
            attempted.intent,
            attempted.expected,
        )

    def matches(self, journal: Journal) -> bool:
        return self == Commit(
            journal.id, journal.intent, journal.actor, journal.operation, journal.expect_revision
        )


@dataclass(frozen=True)
class Active:
    agent: str
    revision: int
    at: datetime
    commit: Commit

    @classmethod
    def parse(cls, raw: bytes) -> Active:
        data = load(raw)
        fields(data, {"agent", "revision", "at", "commit"})
        value = cls(
            match(data["agent"], AGENT),
            natural(data["revision"]),
            _time(data["at"]),
            Commit.parse(data["commit"]),
        )
        if (
            value.commit.operation not in {"set", "migrate"}
            or value.revision != value.commit.expected + 1
        ):
            raise ProjectError("active agent revision and decision disagree")
        return value

    def wire(self) -> bytes:
        return wire(
            {
                "agent": self.agent,
                "revision": self.revision,
                "at": _stamp(self.at),
                "commit": asdict(self.commit),
            }
        )


@dataclass(frozen=True)
class Migration:
    legacy_owner: str
    at: datetime
    commit: Commit

    @classmethod
    def parse(cls, raw: bytes) -> Migration:
        data = load(raw)
        fields(data, {"legacy_owner", "at", "commit", "archive"})
        if data["archive"] != "legacy":
            raise ProjectError("invalid legacy authority archive")
        commit = Commit.parse(data["commit"])
        if commit.operation != "migrate" or commit.expected:
            raise ProjectError("invalid legacy migration decision")
        return cls(match(data["legacy_owner"], AGENT), _time(data["at"]), commit)

    def wire(self) -> bytes:
        return wire(
            {
                "legacy_owner": self.legacy_owner,
                "at": _stamp(self.at),
                "commit": asdict(self.commit),
                "archive": "legacy",
            }
        )

    def owns(self, identity: RepoIdentity) -> bool:
        return identity.birth_ns is None or identity.birth_ns <= int(
            self.at.timestamp() * 1_000_000_000
        )


@dataclass(frozen=True)
class Claim:
    actor: Actor
    revision: int

    @classmethod
    def parse(cls, raw: bytes, generation: str) -> Claim:
        data = load(raw)
        fields(data, {"actor", "revision"})
        item = cls(Actor.parse(data["actor"]), natural(data["revision"]))
        if item.actor.generation != generation:
            raise ProjectError("work claim generation disagrees with its filename")
        return item

    def public(self) -> Json:
        return {**asdict(self.actor), "revision": self.revision}


def _claims(store: Store, key: str) -> dict[str, tuple[Claim, bytes]]:
    return {
        generation: (Claim.parse(raw, generation), raw)
        for generation, raw in _entries(store, key, "claims")
    }


@dataclass(frozen=True)
class Offer:
    outgoing: Actor
    incoming: Actor
    at: datetime
    reference: str | None

    @classmethod
    def parse(cls, value: object) -> Offer:
        data = object_value(value)
        fields(data, {"outgoing", "incoming", "at", "reference"})
        outgoing, incoming = Actor.parse(data["outgoing"]), Actor.parse(data["incoming"])
        if outgoing.agent == incoming.agent:
            raise ProjectError("a cooperative release must name the other agent")
        return cls(outgoing, incoming, _time(data["at"]), _reference(data["reference"]))

    def wire(self) -> Json:
        return {
            "outgoing": asdict(self.outgoing),
            "incoming": asdict(self.incoming),
            "at": _stamp(self.at),
            "reference": self.reference,
        }

    def public(self, lapsed: bool) -> Json:
        return {
            "from": self.outgoing.address,
            "to": self.incoming.address,
            "status": "lapsed" if lapsed else "offered",
            "handover": self.reference,
        }


def _lapse(raw: bytes) -> Offer:
    evidence = load(raw)
    fields(evidence, {"offer", "expired_at"})
    offer = Offer.parse(evidence["offer"])
    if _time(evidence["expired_at"]) < offer.at:
        raise ProjectError("release expiry predates the original offer")
    return offer


@dataclass(frozen=True)
class Ownership:
    identity: RepoIdentity
    owner: str
    revision: int
    release: Offer | None
    commit: Commit
    decision: Json

    @classmethod
    def parse(cls, raw: bytes, identity: RepoIdentity) -> Ownership:
        data = load(raw)
        fields(data, {"identity", "owner", "revision", "release", "commit", "decision"})
        recorded = RepoIdentity.parse(data["identity"])
        owner = match(data["owner"], AGENT)
        revision = natural(data["revision"])
        offer = None if data["release"] is None else Offer.parse(data["release"])
        commit = Commit.parse(data["commit"])
        decision = object_value(data["decision"])
        if (
            not _same_repo(identity, recorded)
            or revision != commit.expected + 1
            or commit.actor.agent != owner
            or commit.operation not in {"claim", "unclaim", "release", "cancel-release", "take"}
            or decision.get("action") != commit.operation
            or (offer is None) != (commit.operation != "release")
            or (offer is not None and offer.outgoing != commit.actor)
        ):
            raise ProjectError("ownership record contradicts its repository, revision, or release")
        _time(decision.get("at"))
        if decision.get("expired_release") is not None:
            Offer.parse(decision["expired_release"])
            match(decision.get("expired_release_id"), ID)
        return cls(recorded, owner, revision, offer, commit, decision)

    def wire(self) -> bytes:
        return wire(
            {
                "identity": self.identity.wire(),
                "owner": self.owner,
                "revision": self.revision,
                "release": self.release.wire() if self.release else None,
                "commit": asdict(self.commit),
                "decision": self.decision,
            }
        )


def _reference(value: object) -> str | None:
    if value is None:
        return None
    reference = text(value)
    if not reference.strip() or any(ord(char) < 32 or ord(char) == 127 for char in reference):
        raise ProjectError("expected a nonempty single-line handover reference")
    return reference


def _eligible(macp: Macp, actor: Actor, clock: datetime) -> bool:
    current = _actor_registration(macp, actor)
    return current is not None and current.actor.same_registration(actor) and current.live(clock)


def _legacy_present(store: Store) -> bool:
    return store.path("seat").exists() or store.path("switches/control.json").exists()


def _migration(store: Store) -> Migration | None:
    data = store.read(MIGRATION)
    return None if data is None else Migration.parse(data)


def _ownership_ready(store: Store) -> None:
    if store.pending("migration") is not None:
        raise ProjectError("legacy migration pending; recover it before ownership changes")
    if _legacy_present(store) and store.read(MIGRATION) is None:
        raise ProjectError("legacy authority must be migrated before ownership changes")


@dataclass
class Snapshot:
    identity: RepoIdentity
    identity_raw: bytes | None
    owner: str | None
    source: str
    ownership: Ownership | None
    ownership_raw: bytes | None
    claims: dict[str, tuple[Claim, bytes]]
    live: list[Claim]
    activities: list[Activity]
    lapsed: bool
    migration: Migration | None

    @classmethod
    def read(cls, macp: Macp, store: Store, identity: RepoIdentity) -> Snapshot:
        identity_raw = _known_identity(store, identity)
        ownership_raw = store.read(f"projects/{identity.key}/ownership.json")
        if ownership_raw is not None and identity_raw is None:
            raise ProjectError("recorded ownership is missing its repository identity")
        ownership = None if ownership_raw is None else Ownership.parse(ownership_raw, identity)
        migration = None if ownership is not None else _migration(store)
        clock = _now()
        if ownership is not None:
            owner, source = ownership.owner, "recorded"
        elif migration and migration.owns(identity):
            owner, source = migration.legacy_owner, "legacy"
        else:
            owner, source = None, "unowned"
        claims = _claims(store, identity.key)
        if claims and identity_raw is None:
            raise ProjectError("work claims are missing their repository identity")
        live: list[Claim] = []
        revision = ownership.revision if ownership else 0
        for claim, _ in claims.values():
            if claim.actor.agent != owner or claim.revision != revision:
                # A prepared transition may update claim files before the owner record.
                if store.pending(f"repo-{identity.key}") is None:
                    raise ProjectError("work claim contradicts recorded owner or revision")
                continue
            current = _actor_registration(macp, claim.actor)
            if (
                current is not None
                and current.actor.same_registration(claim.actor)
                and current.live(clock)
            ):
                live.append(Claim(current.actor, claim.revision))
        offer = ownership.release if ownership else None
        lapsed = offer is not None and not _eligible(macp, offer.incoming, clock)
        if offer and live:
            raise ProjectError("cooperative release conflicts with live work claims")
        return cls(
            identity,
            identity_raw,
            owner,
            source,
            ownership,
            ownership_raw,
            claims,
            live,
            _activities(store, identity.key),
            lapsed,
            migration,
        )

    @property
    def revision(self) -> int:
        return self.ownership.revision if self.ownership is not None else 0

    @property
    def offer(self) -> Offer | None:
        return self.ownership.release if self.ownership is not None else None


def _confirmed(args: argparse.Namespace) -> None:
    if not args.operator_confirmed:
        raise ProjectError("this operation requires --operator-confirmed")


def _expect_revision(expected: int, revision: int) -> None:
    if expected != revision:
        raise ProjectError(f"stale revision: expected current revision {revision}")


def _own(snapshot: Snapshot, actor: Actor) -> None:
    if snapshot.owner != actor.agent:
        raise ProjectError(
            f"repository is owned by {snapshot.owner or 'no agent'}; check ownership before work"
        )


def _credential_free(macp: Macp, argument: str | None) -> str | None:
    reference = _reference(argument)
    if reference is not None and any(
        token in reference for _, entry in macp.records() if (token := entry.get("token"))
    ):
        raise ProjectError("an argument contains a registration credential")
    return reference


def _stopped(
    macp: Macp, snapshot: Snapshot, raw_cutoff: object, requested: list[str]
) -> tuple[str, ...]:
    cutoff = _time(raw_cutoff, whole=True)
    if cutoff > _now():
        raise ProjectError("outgoing stop confirmation is in the future")
    if len(set(requested)) != len(requested):
        raise ProjectError("repeated --stopped-session address")
    if any(
        not re.fullmatch(ADDRESS, name) or not name.startswith(f"{snapshot.owner}:")
        for name in requested
    ):
        raise ProjectError("--stopped-session must name the exact outgoing registration")

    outgoing = [item for item in snapshot.activities if item.actor.agent == snapshot.owner]
    by_generation = {item.actor.generation: item for item in outgoing}
    historical = {item.actor.generation: item.actor for item in outgoing}
    historical.update(
        (claim.actor.generation, claim.actor) for claim, _ in snapshot.claims.values()
    )
    scoped = {
        generation: current
        for generation, actor in historical.items()
        if (current := _actor_registration(macp, actor)) is not None
    }
    # A routing name can be reused. Require this generation's own scope evidence.
    for path, record in macp.records():
        if record.get("agent") != snapshot.owner or record.get("project") != snapshot.identity.key:
            continue
        address = macp.named(record)
        if macp.record_file(record) != path:
            raise ProjectError(f"malformed registration evidence: {address}")
        current = Registration.parse(address, record)
        scoped[current.actor.generation] = current
    live_names = {claim.actor.address for claim in snapshot.live}
    names: set[str] = set()
    for name in requested:
        current = _registration(macp, name)
        if current is None or current.actor.address not in live_names:
            raise ProjectError("--stopped-session does not name a live claim in this repository")
        names.add(current.actor.address)

    blockers = set()
    for item in outgoing:
        if item.at > cutoff or item.started > cutoff:
            current = scoped.get(item.actor.generation)
            blockers.add(current.actor.address if current is not None else item.actor.address)
    for generation, current in scoped.items():
        known = by_generation.get(generation)
        if current.started > cutoff or (known is not None and known.started != current.started):
            blockers.add(current.actor.address)
    for claim in snapshot.live:
        evidence = by_generation.get(claim.actor.generation)
        if (
            claim.actor.address not in names
            or evidence is None
            or not evidence.actor.same_registration(claim.actor)
            or evidence.at > cutoff
        ):
            blockers.add(claim.actor.address)
    if blockers:
        raise ProjectError(
            "outgoing work claim, registration, or non-watch activity blocks transfer: "
            + ", ".join(sorted(blockers))
        )
    return tuple(sorted(names))


def _pending_public(pending: Journal | None) -> Json | None:
    return None if pending is None else {"id": pending.id, "operation": pending.operation}


def _validate_pending(store: Store, journal: Journal) -> None:
    store.validate_targets(journal)
    last = journal.changes[-1]
    if journal.scope == "active":
        if last.after is None:
            raise ProjectError("pending active-agent choice is missing")
        before = Active.parse(last.before).revision if last.before is not None else 0
        if before != journal.expect_revision or not Active.parse(last.after).commit.matches(
            journal
        ):
            raise ProjectError("active-agent records do not match the pending decision")
    elif journal.scope == "migration":
        archives, seat, active_change = (
            journal.changes[:-3],
            journal.changes[-3],
            journal.changes[-2],
        )
        if (
            any(change.before is not None or change.after is None for change in archives)
            or seat.before is None
            or archives[0].after != seat.before
            or seat.after is not None
            or active_change.before is not None
            or active_change.after is None
            or last.before is not None
            or last.after is None
        ):
            raise ProjectError("pending migration is missing archival or authority preimages")
        active = Active.parse(active_change.after)
        migrated = Migration.parse(last.after)
        if (
            not migrated.commit.matches(journal)
            or active.commit != migrated.commit
            or active.agent != migrated.legacy_owner
            or active.at != migrated.at
        ):
            raise ProjectError("pending legacy migration decisions disagree")
    else:
        _validate_pending_repo(journal)


def _validate_pending_repo(journal: Journal) -> None:
    identity_change, owner_change = journal.changes[0], journal.changes[-1]
    if identity_change.after is None or (
        identity_change.before is not None and identity_change.before != identity_change.after
    ):
        raise ProjectError("pending repository identity lacks an exact preimage")
    identity = RepoIdentity.parse(load(identity_change.after))
    if identity.key != journal.scope.removeprefix("repo-"):
        raise ProjectError("pending repository identity disagrees with its scope")
    prior = (
        Ownership.parse(owner_change.before, identity) if owner_change.before is not None else None
    )
    revision = prior.revision if prior is not None else 0
    if revision != journal.expect_revision:
        raise ProjectError("repository owner revision does not match its pending decision")
    if journal.revision != revision and (
        owner_change.after is None
        or not Ownership.parse(owner_change.after, identity).commit.matches(journal)
    ):
        raise ProjectError("pending repository owner does not match its intended decision")
    for change in journal.changes[1:-1]:
        generation = Path(change.path).stem
        if "/lapses/" in change.path:
            if (
                prior is None
                or prior.commit.id != generation
                or change.before is not None
                or change.after is None
                or _lapse(change.after) != prior.release
            ):
                raise ProjectError("pending expiry does not match its original release")
            continue
        if (
            change.before is not None
            and Claim.parse(change.before, generation).revision != revision
        ):
            raise ProjectError("prior claim disagrees with pending ownership revision")
        if change.after is not None:
            claim = Claim.parse(change.after, generation)
            if (
                journal.operation != "claim"
                or claim.actor != journal.actor
                or claim.revision != journal.revision
            ):
                raise ProjectError("intended claim disagrees with the pending actor or revision")


def _active_status(store: Store) -> Json:
    result: Json = {"active_agent": None, "revision": 0, "pending": None}
    try:
        pending = store.pending("migration") or store.pending("active")
        result["pending"] = _pending_public(pending)
        if pending is not None:
            _validate_pending(store, pending)
        raw = store.read(ACTIVE)
        if raw is not None:
            active = Active.parse(raw)
            result.update(active_agent=active.agent, revision=active.revision)
        elif pending is None and _legacy_present(store):
            result["diagnostic"] = "legacy authority must be migrated"
    except (ProjectError, OSError, UnicodeError) as error:
        result["diagnostic"] = str(error)
    return result


def _repo_status(macp: Macp, store: Store, identity: RepoIdentity | None) -> Json:
    result: Json = {
        "project": identity.key if identity else None,
        "common_dir": str(identity.common_dir) if identity else None,
        "owner": None,
        "owner_source": None,
        "revision": 0,
        "release": None,
        "claims": [],
        "pending": None,
    }
    if identity is None:
        return result
    try:
        pending = store.pending(f"repo-{identity.key}")
        result["pending"] = _pending_public(pending)
        if pending is not None:
            _validate_pending(store, pending)
        _ownership_ready(store)
        state = Snapshot.read(macp, store, identity)
        result.update(
            owner=state.owner,
            owner_source=state.source,
            revision=state.revision,
            release=state.offer.public(state.lapsed) if state.offer else None,
            claims=[claim.public() for claim in state.live],
        )
    except (ProjectError, OSError, UnicodeError) as error:
        result["diagnostic"] = str(error)
    return result


def _pending_guard(store: Store, scope: str) -> None:
    pending = store.pending(scope)
    if pending is not None:
        raise ProjectError(
            f"{pending.operation} transaction {pending.id} is pending; recover it first"
        )


def _ownership_raw_path(key: str) -> str:
    return f"projects/{key}/ownership.json"


def _claim_path(key: str, actor: Actor) -> str:
    return f"projects/{key}/claims/{actor.generation}.json"


def _retire_claims(state: Snapshot) -> list[Change]:
    return [
        Change(_claim_path(state.identity.key, claim.actor), raw, None)
        for claim, raw in state.claims.values()
    ]


def _claim_change(state: Snapshot, actor: Actor, revision: int) -> Change:
    prior = state.claims.get(actor.generation)
    return Change(
        _claim_path(state.identity.key, actor),
        prior[1] if prior else None,
        wire({"actor": asdict(actor), "revision": revision}),
    )


def _repo_proposal(
    macp: Macp, args: argparse.Namespace, state: Snapshot, commit: Commit
) -> tuple[int, list[Change]]:
    identity, actor, revision = state.identity, commit.actor, state.revision
    offer, owner = state.offer, state.owner
    next_offer: Offer | None = None
    previous = state.identity_raw
    changes = [Change(_identity_path(identity.key), previous, previous or wire(identity.wire()))]
    decision: Json = {"action": commit.operation, "at": _stamp(_now())}
    if state.lapsed and offer is not None:
        assert state.ownership is not None
        released = state.ownership.commit.id
        decision["expired_release"] = offer.wire()
        decision["expired_release_id"] = released
        expiry = wire({"offer": offer.wire(), "expired_at": _stamp(max(_now(), offer.at))})
        changes.append(Change(f"projects/{identity.key}/lapses/{released}.json", None, expiry))

    if args.action == "claim":
        if getattr(args, "new_repo", False):
            _confirmed(args)
            if state.ownership is not None or (
                state.source == "legacy" and identity.birth_ns is not None
            ):
                raise ProjectError("repository already has ownership or predates migration")
            owner = None
            decision["operator_confirmed_new_repo"] = True
        if owner is not None and owner != actor.agent:
            _own(state, actor)
        if offer and not state.lapsed:
            raise ProjectError("repository has an outstanding cooperative release")
        if state.ownership is not None and not state.lapsed:
            changes.append(_claim_change(state, actor, revision))
            changes.append(
                Change(_ownership_raw_path(identity.key), state.ownership_raw, state.ownership_raw)
            )
            return revision, changes
        if state.lapsed:
            changes.extend(
                change
                for change in _retire_claims(state)
                if change.path != _claim_path(identity.key, actor)
            )
        changes.append(_claim_change(state, actor, revision + 1))
        owner = actor.agent
    elif args.action == "unclaim":
        _own(state, actor)
        raw = state.claims.get(actor.generation)
        if raw is not None and not raw[0].actor.same_registration(actor):
            raise ProjectError("work claim does not match this registration epoch")
        if not state.lapsed:
            changes.append(Change(_claim_path(identity.key, actor), raw[1] if raw else None, None))
            changes.append(
                Change(_ownership_raw_path(identity.key), state.ownership_raw, state.ownership_raw)
            )
            return revision, changes
        changes.extend(_retire_claims(state))
    elif args.action == "release":
        _own(state, actor)
        if offer is not None and not state.lapsed:
            raise ProjectError("repository already has an outstanding cooperative release")
        address = match(args.to, ADDRESS)
        target = _registration(macp, address)
        if target is None or target.actor.agent == actor.agent or not target.live(_now()):
            raise ProjectError("release requires a live named registration of the other agent")
        competing = [
            claim.actor.address for claim in state.live if not claim.actor.same_registration(actor)
        ]
        if competing:
            raise ProjectError("competing live work claims: " + ", ".join(sorted(competing)))
        next_offer = Offer(actor, target.actor, _now(), _credential_free(macp, args.handover))
        changes.extend(_retire_claims(state))
    elif args.action == "cancel-release":
        _own(state, actor)
        if offer is None:
            raise ProjectError("repository has no cooperative release to cancel")
        decision["cancelled_release"] = offer.wire()
        changes.extend(_retire_claims(state))
    elif args.action == "take":
        _confirmed(args)
        if owner is None or owner == actor.agent:
            raise ProjectError("take requires a repository owned by the other agent")
        decision.update(method=args.method, handover=_credential_free(macp, args.handover))
        if args.method == "cooperative":
            if args.outgoing_stopped_at is not None or args.stopped_session:
                raise ProjectError("cooperative take has no stopped-writer options")
            if offer is None or state.lapsed or not offer.incoming.same_registration(actor):
                raise ProjectError("no eligible cooperative release for this registration")
            decision["release"] = offer.wire()
        else:
            if offer is not None and not state.lapsed:
                raise ProjectError("use the outstanding cooperative release or have it cancelled")
            if args.method == "reconstruct" and decision["handover"] is None:
                raise ProjectError("reconstructed transfer requires a handover reference")
            decision["stopped_sessions"] = list(
                _stopped(
                    macp,
                    state,
                    args.outgoing_stopped_at,
                    args.stopped_session,
                )
            )
            decision["outgoing_stopped_at"] = args.outgoing_stopped_at
        owner = actor.agent
        changes.extend(_retire_claims(state))
    else:
        raise ProjectError("unknown guarded repository operation")

    assert owner is not None
    updated = Ownership(identity, owner, revision + 1, next_offer, commit, decision)
    changes.append(Change(_ownership_raw_path(identity.key), state.ownership_raw, updated.wire()))
    return updated.revision, changes


def _mutate_active(macp: Macp, store: Store, args: argparse.Namespace, actor: Actor) -> Json:
    _ownership_ready(store)
    _pending_guard(store, "active")
    _confirmed(args)
    previous = store.read(ACTIVE)
    active = None if previous is None else Active.parse(previous)
    revision = active.revision if active else 0
    commit = Commit.new(args, actor, args.expect_revision)
    if active is not None and active.commit.retries(commit):
        return _active_status(store)
    _expect_revision(args.expect_revision, revision)
    updated = Active(args.agent, revision + 1, _now(), commit)
    store.prepare(
        commit.journal("active", revision + 1, [Change(ACTIVE, previous, updated.wire())])
    )
    return _active_status(store)


def _mutate_repo(
    macp: Macp,
    store: Store,
    args: argparse.Namespace,
    identity: RepoIdentity,
    actor: Actor,
    record: Record,
) -> Json:
    _ownership_ready(store)
    scope = f"repo-{identity.key}"
    _pending_guard(store, scope)
    state = Snapshot.read(macp, store, identity)
    commit = Commit.new(args, actor, args.expect_revision)
    if state.ownership is not None and state.ownership.commit.retries(commit):
        return _repo_status(macp, store, identity)
    _expect_revision(args.expect_revision, state.revision)
    registration = Registration.parse(actor.address, record)
    if args.action == "activity":
        _own(state, actor)
        if state.offer or not any(claim.actor.same_registration(actor) for claim in state.live):
            raise ProjectError("a live work claim is required before protected repository activity")
        _credential_free(macp, args.operation)
        _record_activity(store, registration, identity.key)
    else:
        revision, changes = _repo_proposal(macp, args, state, commit)
        store.prepare(
            commit.journal(scope, revision, changes),
            lambda: _record_activity(store, registration, identity.key),
        )
    return _repo_status(macp, store, identity)


def _migrate(store: Store, args: argparse.Namespace, actor: Actor) -> Json:
    _confirmed(args)
    _expect_revision(args.expect_revision, 0)
    _pending_guard(store, "migration")
    _pending_guard(store, "active")
    commit = Commit.new(args, actor, 0)
    previous = _migration(store)
    if previous is not None:
        if previous.commit.retries(commit):
            return _active_status(store)
        raise ProjectError("legacy authority was already migrated")
    if store.read(ACTIVE) is not None:
        raise ProjectError("an active-agent record already exists")
    owner, evidence = legacy_snapshot(store.root)
    clock = _now()
    active = Active(owner, 1, clock, commit)
    migrated = Migration(owner, clock, commit)
    changes = [Change("legacy/seat", None, evidence["seat"])]
    changes.extend(
        Change(f"legacy/{name}", None, raw)
        for name, raw in sorted(evidence.items())
        if name != "seat"
    )
    changes.extend(
        (
            Change("seat", evidence["seat"], None),
            Change(ACTIVE, None, active.wire()),
            Change(MIGRATION, None, migrated.wire()),
        )
    )
    store.prepare(commit.journal("migration", 1, changes))
    return _active_status(store)


def _may_recover(macp: Macp, actor: Actor, recorder: Actor, *, repository: bool) -> bool:
    if recorder.same_registration(actor):
        return True
    if not repository or recorder.agent != actor.agent:
        return False
    original = _actor_registration(macp, recorder)
    if original is None:
        return True
    if original.actor.liveness < recorder.liveness:
        raise ProjectError("recorded registration liveness epoch moved backwards")
    return (
        original.ended
        or original.scanned < _now() - LIVE_FOR
        or original.actor.liveness > recorder.liveness
    )


def _recover(
    macp: Macp,
    store: Store,
    args: argparse.Namespace,
    actor: Actor,
    scope: str,
    identity: RepoIdentity | None = None,
) -> None:
    _confirmed(args)
    transaction = match(args.transaction, ID)
    if scope == "active":
        migration = store.pending("migration")
        if migration is not None and migration.id == transaction:
            scope = "migration"
        elif migration is None and store.completed("migration", transaction) is not None:
            scope = "migration"
        else:
            _ownership_ready(store)
    else:
        _ownership_ready(store)
    pending = store.pending(scope)
    if pending is None:
        completed = store.completed(scope, transaction)
        if completed is not None and _may_recover(
            macp, actor, completed, repository=identity is not None
        ):
            if identity is not None and _known_identity(store, identity) is None:
                raise ProjectError("completed transaction is missing its repository identity")
            return
        raise ProjectError("no matching scoped transaction to recover")
    if pending.id != transaction:
        raise ProjectError("pending transaction does not match the requested ID")
    if not _may_recover(macp, actor, pending.actor, repository=identity is not None):
        if identity is not None and actor.agent == pending.actor.agent:
            raise ProjectError(
                "the recorded registration is still live; only it may recover this transaction"
            )
        raise ProjectError(
            "only the recorded registration generation and role may recover this transaction"
        )
    _validate_pending(store, pending)
    if identity is not None:
        _known_identity(store, identity)
        expected_path = _identity_path(identity.key)
        intended = next(
            (change.after for change in pending.changes if change.path == expected_path), None
        )
        if intended is None or not _same_repo(RepoIdentity.parse(load(intended)), identity):
            raise ProjectError("pending repository identity changed")
    if scope == "migration" and store.read("seat") is not None:
        _, evidence = legacy_snapshot(store.root)
        archives = {
            change.path.removeprefix("legacy/"): change.after
            for change in pending.changes
            if change.path.startswith("legacy/")
        }
        if evidence != archives:
            raise ProjectError("legacy evidence changed after migration was prepared")
    store.apply(pending)


def release_events(macp: Macp, record: Record) -> list[Event]:
    """Return scoped lapsed-release notifications for the watching outgoing registration."""
    if record.get("macp") != PROTOCOL_VERSION:
        return []
    actor = Registration.parse(macp.named(record), record).actor
    store = _store(macp)
    result: list[Event] = []
    for directory in _project_dirs(store):
        key = directory.name
        try:
            if store.pending(f"repo-{key}") is not None:
                continue
            raw = store.read(_ownership_raw_path(key))
            if raw is None:
                continue
            identity = RepoIdentity.parse(load(store.require(_identity_path(key))))
            owner = Ownership.parse(raw, identity)
            offer = owner.release
            expired = {
                release_id: _lapse(data) for release_id, data in _entries(store, key, "lapses", ID)
            }
            if offer is not None and not _eligible(macp, offer.incoming, _now()):
                expired[owner.commit.id] = offer
            for release_id, original in expired.items():
                if original.outgoing.same_generation(actor):
                    result.append(
                        {
                            "event": "release-lapsed",
                            "id": f"/{release_id}/release-lapsed",
                            "project": key,
                            "message": original.incoming.address,
                        }
                    )
        except (ProjectError, OSError, UnicodeError):
            continue
    return result


def _find(args: argparse.Namespace) -> RepoIdentity | None:
    selected = getattr(args, "project", None)
    return resolve_project(Path(selected) if selected is not None else Path.cwd())


def _read_status(
    macp: Macp, args: argparse.Namespace, *, repo: bool
) -> tuple[Json, Json, str | None]:
    identity, diagnostic = None, None
    address: str | None = getattr(args, "address", None)
    if repo:
        try:
            identity = _find(args)
        except (ProjectError, OSError, UnicodeError) as error:
            diagnostic = str(error)
    store = _store(macp)
    try:
        with _read_locked(macp):
            active = _active_status(store)
            project = _repo_status(macp, store, identity)
            if address and re.fullmatch(ADDRESS, address):
                current = _registration(macp, address)
                if current is not None:
                    address = current.actor.address
    except (ProjectError, OSError, UnicodeError) as error:
        active = {"active_agent": None, "revision": 0, "pending": None, "diagnostic": str(error)}
        project = _repo_status(macp, store, None)
        diagnostic = diagnostic or str(error)
    if diagnostic is not None:
        project["diagnostic"] = diagnostic
    return active, project, address


def _print_active(active: Json) -> None:
    print(f"Active agent: {active['active_agent'] or 'unset'} (revision {active['revision']}).")
    if active.get("pending") is not None:
        print(f"Active-agent change pending: {object_value(active['pending'])['id']}.")
    if active.get("diagnostic") is not None:
        print(f"Read-only: {active['diagnostic']}.")


def _print_repo(project: Json, address: str | None = None) -> None:
    if project["project"] is None:
        print("No Git repository identified.")
    else:
        print(
            f"Repository owner: {project['owner'] or 'unowned'} (revision {project['revision']})."
        )
    if project.get("diagnostic") is not None:
        print(f"Read-only: {project['diagnostic']}.")
    elif project["pending"] is not None:
        print(f"Read-only: repository change pending {object_value(project['pending'])['id']}.")
    elif project["project"] is not None:
        claims = project["claims"]
        if (
            isinstance(claims, list)
            and address
            and any(claim.get("address") == address for claim in claims)
        ):
            print(f"Live work claim: {address}.")
        else:
            print("Read-only until this session has a live work claim.")


def who(macp: Macp, args: argparse.Namespace) -> int:
    active, project, address = _read_status(macp, args, repo=True)
    if getattr(args, "json", False):
        print(json.dumps({"active": active, "repo": project}, sort_keys=True))
    else:
        _print_active(active)
        _print_repo(project, address)
    return 0


def run(macp: Macp, args: argparse.Namespace) -> int:
    is_repo = args.command == "repo"
    if args.action == "status":
        active, repo, _ = _read_status(macp, args, repo=is_repo)
        if is_repo and repo["project"] is None:
            raise ProjectError(
                str(repo.get("diagnostic", "no Git repository at the selected directory"))
            )
        if args.json:
            print(json.dumps(repo if is_repo else active, sort_keys=True))
        elif is_repo:
            _print_repo(repo)
        else:
            _print_active(active)
        return 0
    identity = _find(args) if is_repo else None
    if is_repo and identity is None:
        raise ProjectError("no Git repository at the selected directory")
    if macp.root.is_symlink() or macp.registry.is_symlink():
        raise ProjectError("symlinked MACP runtime or registry")
    store = _store(macp)
    with macp.locked():
        actor, record = _actor(macp, args)
        if args.action == "recover":
            scope = "active" if identity is None else f"repo-{identity.key}"
            _recover(macp, store, args, actor, scope, identity)
            result = (
                _active_status(store) if identity is None else _repo_status(macp, store, identity)
            )
        elif args.command == "migrate":
            result = _migrate(store, args, actor)
        elif identity is None:
            result = _mutate_active(macp, store, args, actor)
        else:
            result = _mutate_repo(macp, store, args, identity, actor, record)
    print(json.dumps(result, sort_keys=True))
    return 0


def _revision(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("expected a nonnegative revision")
    return int(value)


def add_commands(commands: argparse._SubParsersAction[ParserT]) -> None:
    active = commands.add_parser("active").add_subparsers(dest="action", required=True)
    repo = commands.add_parser("repo").add_subparsers(dest="action", required=True)

    def authenticated(parser: ParserT, *, recover: bool = False) -> ParserT:
        parser.add_argument("--as", dest="address", required=True)
        parser.add_argument("--token", required=True)
        parser.add_argument("--operator-confirmed", action="store_true")
        if recover:
            parser.add_argument("--transaction", required=True)
        else:
            parser.add_argument("--expect-revision", required=True, type=_revision)
        return parser

    def repository(name: str) -> ParserT:
        command = repo.add_parser(name)
        command.add_argument("--project")
        return command

    active.add_parser("status").add_argument("--json", action="store_true")
    authenticated(active.add_parser("set")).add_argument(
        "--agent", choices=["claude", "codex"], required=True
    )
    authenticated(active.add_parser("recover"), recover=True)
    repository("status").add_argument("--json", action="store_true")
    authenticated(repository("claim")).add_argument("--new-repo", action="store_true")
    authenticated(repository("unclaim"))
    authenticated(repository("activity")).add_argument("--operation")
    release = authenticated(repository("release"))
    release.add_argument("--to", required=True)
    release.add_argument("--handover")
    authenticated(repository("cancel-release"))
    take = authenticated(repository("take"))
    take.add_argument("--method", choices=["cooperative", "reconstruct", "direct"], required=True)
    take.add_argument("--handover")
    take.add_argument("--outgoing-stopped-at")
    take.add_argument("--stopped-session", action="append", default=[])
    authenticated(repository("recover"), recover=True)
    authenticated(commands.add_parser("migrate")).set_defaults(action="migrate")
