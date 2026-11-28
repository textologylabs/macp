"""Guarded ownership switches and their replayable filesystem transactions."""

from __future__ import annotations

import argparse
import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlsplit

from macp import PROTOCOL_VERSION

if TYPE_CHECKING:
    from .cli import Macp

Agent = str
Json = dict[str, object]
ParserT = TypeVar("ParserT", bound=argparse.ArgumentParser)
AGENT = r"(?:claude|codex)"
SEAT = r"[A-Z0-9]{1,8}"
ADDRESS = rf"{AGENT}:[a-z0-9]+(?:-[a-z0-9]+)*"
UTC = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
LEGACY_UTC = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?Z"
TAG = rf"MACP switch [0-9]+ · {SEAT}(?: · [^\r\n]+)?"
CONTROL = "switches/control.json"
PENDING = "switches/pending"
ACTIVITY_SCHEMA = 1
TARGET = re.compile(
    rf"seat|handover/{SEAT}\.md|switches/(?:control\.json|[0-9]+/"
    rf"(?:manifest\.json|roster|baseline/{SEAT}\.md|releases/{SEAT}\.json|receipts/{SEAT}\.json))"
)
ARCHIVE = re.compile(r"archive/switch-[1-9][0-9]*-abort-[1-9][0-9]*")


class SwitchError(Exception):
    """The guarded operation could not safely complete."""


class InactiveVeto(SwitchError):
    """Registration activity invalidated an inactive seat's release."""


def _checkpoint(label: str) -> None:
    """Test seam for interruption after a durable write."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().isoformat(timespec="seconds").replace("+00:00", "Z")


def _time(value: str, *, canonical: bool = False) -> datetime:
    if not re.fullmatch(UTC if canonical else LEGACY_UTC, value):
        raise SwitchError("expected a valid UTC timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise SwitchError("expected a valid UTC timestamp") from error


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wire(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _object(value: object) -> Json:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise SwitchError("invalid JSON object in guarded switch data")
    return dict(value)


def _array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise SwitchError("expected a JSON array")
    return list(value)


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise SwitchError("expected a string in guarded switch data")
    return value


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SwitchError("expected a nonnegative integer in guarded switch data")
    return value


def _digest(value: object) -> str:
    word = _string(value)
    if not re.fullmatch(r"[0-9a-f]{64}", word):
        raise SwitchError("expected a SHA-256 digest")
    return word


def _load(data: bytes) -> object:
    try:
        return json.loads(data)
    except (UnicodeError, ValueError) as error:
        raise SwitchError("invalid JSON in guarded switch data") from error


def _fields(data: Json, required: set[str], *, optional: set[str] | None = None) -> None:
    if not required <= data.keys() or data.keys() - required - (optional or set()):
        raise SwitchError("missing or unknown fields in guarded switch data")


def _read(path: Path) -> bytes | None:
    if path.is_symlink():
        raise SwitchError(f"symlinked runtime path: {path.name}")
    if not path.exists():
        return None
    if not path.is_file():
        raise SwitchError(f"expected a regular file: {path.name}")
    return path.read_bytes()


def _required(path: Path) -> bytes:
    data = _read(path)
    if data is None:
        raise SwitchError(f"missing {path.name}")
    return data


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(path: Path, root: Path) -> None:
    if path != root and not path.exists():
        _mkdir(path.parent, root)
        path.mkdir(mode=0o700)
        _fsync_dir(path.parent)
    if path.is_symlink() or not path.is_dir():
        raise SwitchError(f"unsafe runtime directory: {path.name}")


def _install(path: Path, data: bytes, root: Path, *, exclusive: bool) -> None:
    _mkdir(path.parent, root)
    with tempfile.NamedTemporaryFile(
        mode="wb", dir=path.parent, prefix=".switch-", delete=False
    ) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            if exclusive:
                os.link(temporary, path, follow_symlinks=False)
            else:
                temporary.replace(path)
            _fsync_dir(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def shared_lock(macp: Macp) -> Iterator[None]:
    """Read without publishing a lock marker, using the registry directory flock."""
    if macp.root.is_symlink() or macp.registry.is_symlink():
        raise SwitchError("symlinked runtime or registry directory")
    if not macp.registry.exists():
        # A missing registry cannot authorize any 1.2 writer.
        if (macp.root / "switches").exists():
            raise SwitchError("guarded switch state exists without a registry")
        yield
        return
    fd = os.open(macp.registry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Seat:
    raw: bytes
    phase: str
    number: int
    outgoing: str
    incoming: str | None
    coordinator: str | None

    @classmethod
    def parse(cls, raw: bytes) -> Seat:
        line = raw.decode("utf-8").removesuffix("\n")
        match = re.fullmatch(
            rf"(owner|releasing|ready): ({AGENT})(?: -> ({AGENT}))?"
            rf" · switch ([0-9]+)(?: · coordinator ({SEAT}))? · since (\S+)",
            line,
        )
        if not match:
            raise SwitchError("invalid seat line")
        phase, outgoing, incoming, number, coordinator, since = match.groups()
        _time(since)
        if phase == "owner":
            if incoming is not None:
                raise SwitchError("owner line has a switch direction")
        elif (
            incoming is None or incoming == outgoing or (phase == "releasing") != bool(coordinator)
        ):
            raise SwitchError("invalid switch direction or coordinator")
        return cls(raw, phase, int(number), outgoing, incoming, coordinator)

    @property
    def line(self) -> str:
        return self.raw.decode("utf-8").removesuffix("\n")


def _phase(
    phase: str,
    number: int,
    outgoing: str,
    incoming: str | None = None,
    coordinator: str | None = None,
) -> Seat:
    direction = outgoing if incoming is None else f"{outgoing} -> {incoming}"
    member = f" · coordinator {coordinator}" if coordinator else ""
    return Seat.parse(
        f"{phase}: {direction} · switch {number}{member} · since {_stamp()}\n".encode()
    )


@dataclass(frozen=True)
class Actor:
    address: str
    seat: str
    generation: str

    @property
    def agent(self) -> Agent:
        return self.address.split(":", 1)[0]

    @classmethod
    def parse(cls, value: object) -> Actor:
        data = _object(value)
        _fields(data, {"address", "seat", "generation"})
        address = _string(data["address"])
        seat = _string(data["seat"])
        if not re.fullmatch(ADDRESS, address) or not re.fullmatch(SEAT, seat):
            raise SwitchError("invalid switch actor")
        return cls(address, seat, _digest(data["generation"]))


def _actor(macp: Macp, address: str, token: str) -> Actor:
    if not re.fullmatch(ADDRESS, address):
        raise SwitchError("guarded commands require a named registration")
    record = macp.current(address, token)
    seat = record.get("seat", "")
    last_scan = record.get("last-scan", "")
    if record.get("test-only") == "true" or not re.fullmatch(SEAT, seat):
        raise SwitchError("a current non-test seat registration is required")
    if _time(last_scan) < _now() - timedelta(hours=1):
        raise SwitchError("inactive seat registration")
    return Actor(address, seat, _sha(token.encode()))


@dataclass(frozen=True)
class RosterEntry:
    repo: Path
    claude: str
    codex: str


def _roster(raw: bytes, *, resolve: bool) -> dict[str, RosterEntry]:
    seats: dict[str, RosterEntry] = {}
    for line in raw.decode("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4 or not re.fullmatch(SEAT, parts[0]) or parts[0] in seats:
            raise SwitchError("invalid roster or duplicate seat")
        seat, root, a, b = parts
        parsed: dict[str, str] = {}
        for assignment in (a, b):
            agent, separator, mode = assignment.partition(":")
            agent, mode = agent.strip(), mode.strip()
            if not separator or not re.fullmatch(AGENT, agent) or agent in parsed or not mode:
                raise SwitchError("roster needs one approval mode for each agent")
            parsed[agent] = mode
        repo = Path(root).expanduser()
        if not repo.is_absolute():
            raise SwitchError("roster repository paths must be absolute")
        if resolve:
            repo = repo.resolve(strict=True)
            if not repo.is_dir():
                raise SwitchError("roster repository must be a directory")
        seats[seat] = RosterEntry(repo, parsed["claude"], parsed["codex"])
    if not seats:
        raise SwitchError("roster must contain at least one seat")
    return seats


@dataclass(frozen=True)
class Header:
    number: int
    seat: str
    outgoing: str
    incoming: str
    inactive: str | None

    @classmethod
    def parse(cls, data: bytes, *, legacy: bool = False) -> Header:
        line, separator, body = data.partition(b"\n")
        if not separator or not body.strip():
            raise SwitchError("handover header or body is missing")
        body.decode("utf-8")
        match = re.fullmatch(
            rf"switch: ([0-9]+) · seat: ({SEAT}) · ({AGENT}) -> ({AGENT}) · status: (.+)",
            line.decode("utf-8"),
        )
        if not match:
            raise SwitchError("malformed handover header")
        number, seat, outgoing, incoming, status = match.groups()
        if outgoing == incoming:
            raise SwitchError("invalid handover direction")
        if status == "released":
            return cls(int(number), seat, outgoing, incoming, None)
        confirmed = r".+" if legacy else "the operator"
        timestamp = LEGACY_UTC if legacy else UTC
        stamp = re.fullmatch(rf"no live session, confirmed by {confirmed} at ({timestamp})", status)
        if not stamp:
            raise SwitchError("invalid inactive handover status or timestamp")
        _time(stamp[1], canonical=not legacy)
        return cls(int(number), seat, outgoing, incoming, stamp[1])

    @property
    def tag(self) -> str:
        return f"MACP switch {self.number} · {self.seat}"

    def line(self) -> bytes:
        status = (
            f"no live session, confirmed by the operator at {self.inactive}"
            if self.inactive
            else "released"
        )
        return (
            f"switch: {self.number} · seat: {self.seat} · {self.outgoing} -> {self.incoming}"
            f" · status: {status}\n"
        ).encode()


def _blob(data: bytes | None) -> Json | None:
    if data is None:
        return None
    return {"sha256": _sha(data), "base64": base64.b64encode(data).decode("ascii")}


def _unblob(value: object) -> bytes | None:
    if value is None:
        return None
    obj = _object(value)
    _fields(obj, {"sha256", "base64"})
    try:
        data = base64.b64decode(_string(obj["base64"]), validate=True)
    except (ValueError, binascii.Error) as error:
        raise SwitchError("invalid staged file contents") from error
    if _sha(data) != _digest(obj["sha256"]):
        raise SwitchError("staged file digest mismatch")
    return data


@dataclass(frozen=True)
class Change:
    name: str
    before: bytes | None
    after: bytes | None

    @classmethod
    def parse(cls, value: object) -> Change:
        data = _object(value)
        _fields(data, {"name", "before", "after"})
        name = _string(data["name"])
        if not TARGET.fullmatch(name):
            raise SwitchError("unsafe transaction path")
        return cls(name, _unblob(data["before"]), _unblob(data["after"]))

    def wire(self) -> Json:
        return {"name": self.name, "before": _blob(self.before), "after": _blob(self.after)}


@dataclass(frozen=True)
class Archive:
    path: str
    files: dict[str, bytes]

    @classmethod
    def parse(cls, obj: object) -> Archive:
        data = _object(obj)
        _fields(data, {"path", "files"})
        path = _string(data["path"])
        if not ARCHIVE.fullmatch(path):
            raise SwitchError("invalid archive path")
        files: dict[str, bytes] = {}
        for name, payload in _object(data["files"]).items():
            if not re.fullmatch(
                rf"seat|roster|reason\.txt|manifest\.json|handover/{SEAT}\.md", name
            ):
                raise SwitchError("invalid archive file name")
            contents = _unblob(payload)
            if contents is None:
                raise SwitchError("archive file contents are absent")
            files[name] = contents
        if not {"seat", "roster", "reason.txt", "manifest.json"} <= files.keys():
            raise SwitchError("incomplete abort archive")
        return cls(path, files)

    def wire(self) -> Json:
        return {
            "path": self.path,
            "files": {key: _blob(value) for key, value in self.files.items()},
        }


@dataclass(frozen=True)
class Guard:
    revision: int
    high_water: int
    current: int | None
    seat: Seat
    last_intent: str | None
    last_id: str | None
    last_actor: Actor | None

    @classmethod
    def parse(cls, raw: bytes) -> Guard:
        data = _object(_load(raw))
        _fields(
            data,
            {"revision", "high_water", "current", "seat", "last_intent", "last_id", "last_actor"},
        )
        current = _integer(data["current"]) if data["current"] is not None else None
        seat = Seat.parse(_string(data["seat"]).encode())
        high_water = _integer(data["high_water"])
        if high_water < seat.number or (current is not None and current != seat.number):
            raise SwitchError("inconsistent switch control record")
        revision = _integer(data["revision"])
        if not revision:
            raise SwitchError("invalid committed revision")
        return cls(
            revision,
            high_water,
            current,
            seat,
            _digest(data["last_intent"]),
            _string(data["last_id"]),
            Actor.parse(data["last_actor"]),
        )

    def wire(self) -> bytes:
        return _wire(
            {
                "revision": self.revision,
                "high_water": self.high_water,
                "current": self.current,
                "seat": self.seat.raw.decode(),
                "last_intent": self.last_intent,
                "last_id": self.last_id,
                "last_actor": asdict(self.last_actor) if self.last_actor else None,
            }
        )


@dataclass(frozen=True)
class Journal:
    id: str
    action: str
    actor: Actor
    number: int
    roster: bytes
    changes: list[Change]
    archive: Archive | None = None

    def wire(self) -> bytes:
        return _wire(
            {
                "id": self.id,
                "action": self.action,
                "actor": asdict(self.actor),
                "number": self.number,
                "roster": _blob(self.roster),
                "changes": [change.wire() for change in self.changes],
                "archive": self.archive.wire() if self.archive else None,
            }
        )

    @classmethod
    def parse(cls, raw: bytes) -> Journal:
        obj = _object(_load(raw))
        _fields(obj, {"id", "action", "actor", "number", "roster", "changes", "archive"})
        identity = _string(obj["id"])
        action = _string(obj["action"])
        if not re.fullmatch(r"[a-f0-9]{32}", identity) or action not in MUTATIONS:
            raise SwitchError("invalid pending transaction identity")
        changes = [Change.parse(entry) for entry in _array(obj["changes"])]
        names = [change.name for change in changes]
        if not names or names[-1] != CONTROL or len(set(names)) != len(names):
            raise SwitchError("invalid pending transaction destinations")
        expected = changes[-1].before
        intended = changes[-1].after
        if intended is None:
            raise SwitchError("pending transaction has no intended control record")
        after = Guard.parse(intended)
        revision = Guard.parse(expected).revision if expected is not None else 0
        if after.revision != revision + 1 or after.last_id != identity:
            raise SwitchError("pending transaction control record does not match")
        roster = _unblob(obj["roster"])
        if not roster:
            raise SwitchError("pending transaction has no roster")
        archive = Archive.parse(obj["archive"]) if obj["archive"] is not None else None
        number = _integer(obj["number"])
        if action == "assume":
            if len(changes) < 2 or changes[-2].name != "seat" or changes[-2].before is None:
                raise SwitchError("pending assumption has no original seat")
            previous = Seat.parse(changes[-2].before)
            if previous.phase == "releasing":
                if (
                    archive is None
                    or previous.number >= number
                    or archive.files["seat"] != previous.raw
                    or not archive.path.startswith(f"archive/switch-{previous.number}-abort-")
                ):
                    raise SwitchError("pending assumption lacks its interrupted release archive")
            elif previous.phase != "owner" or archive is not None:
                raise SwitchError("pending assumption has an invalid phase or archive")
        elif (action == "abort") != (archive is not None):
            raise SwitchError("pending transaction archive does not match the command")
        return cls(
            identity,
            action,
            Actor.parse(obj["actor"]),
            number,
            roster,
            changes,
            archive,
        )


@dataclass(frozen=True)
class Manifest:
    number: int
    outgoing: str
    incoming: str
    coordinator: Actor
    previous_seat: Seat
    previous_switch: int | None
    roster_digest: str
    roots: dict[str, Path]
    baseline: dict[str, str | None]
    kind: str = "cooperative"
    outgoing_stopped_at: str | None = None
    watching_outgoing: tuple[str, ...] = ()
    supersedes: int | None = None

    @classmethod
    def parse(cls, data: bytes) -> Manifest:
        value = _object(_load(data))
        _fields(
            value,
            {
                "number",
                "outgoing",
                "incoming",
                "coordinator",
                "previous_seat",
                "previous_switch",
                "roster_sha256",
                "roots",
                "baseline",
            },
            optional={"kind", "outgoing_stopped_at", "watching_outgoing", "supersedes"},
        )
        outgoing, incoming = _string(value["outgoing"]), _string(value["incoming"])
        if (
            not re.fullmatch(AGENT, outgoing)
            or not re.fullmatch(AGENT, incoming)
            or outgoing == incoming
        ):
            raise SwitchError("invalid recorded switch direction")
        actor = Actor.parse(value["coordinator"])
        previous = Seat.parse(_string(value["previous_seat"]).encode())
        prior = _integer(value["previous_switch"]) if value["previous_switch"] is not None else None
        kind = _string(value.get("kind", "cooperative"))
        if kind not in {"cooperative", "assumed"}:
            raise SwitchError("invalid switch kind")
        stopped_at = None
        watching: tuple[str, ...] = ()
        supersedes = None
        number = _integer(value["number"])
        if kind == "assumed":
            stopped_at = _string(value.get("outgoing_stopped_at"))
            _time(stopped_at, canonical=True)
            watching = tuple(_string(item) for item in _array(value.get("watching_outgoing", [])))
            if len(set(watching)) != len(watching) or any(
                not re.fullmatch(ADDRESS, name) or not name.startswith(outgoing + ":")
                for name in watching
            ):
                raise SwitchError("invalid outgoing watchers in assumption manifest")
            if "supersedes" in value:
                supersedes = _integer(value["supersedes"])
                if not previous.number < supersedes < number:
                    raise SwitchError("invalid superseded switch number")
        elif {"outgoing_stopped_at", "watching_outgoing", "supersedes"} & value.keys():
            raise SwitchError("cooperative switch has assumption metadata")
        coordinator_agent = incoming if kind == "assumed" else outgoing
        if (
            actor.agent != coordinator_agent
            or previous.phase != "owner"
            or previous.outgoing != outgoing
        ):
            raise SwitchError("invalid recorded switch owner or coordinator")
        if prior is not None and prior != previous.number:
            raise SwitchError("invalid previous switch in manifest")
        roots = {seat: Path(_string(root)) for seat, root in _object(value["roots"]).items()}
        baseline = {
            seat: _digest(digest) if digest is not None else None
            for seat, digest in _object(value["baseline"]).items()
        }
        if (
            set(roots) != set(baseline)
            or actor.seat not in roots
            or any(
                not re.fullmatch(SEAT, seat) or not root.is_absolute()
                for seat, root in roots.items()
            )
        ):
            raise SwitchError("invalid frozen roster manifest")
        return cls(
            number,
            outgoing,
            incoming,
            actor,
            previous,
            prior,
            _digest(value["roster_sha256"]),
            roots,
            baseline,
            kind,
            stopped_at,
            watching,
            supersedes,
        )

    def wire(self) -> bytes:
        data = {
            "number": self.number,
            "outgoing": self.outgoing,
            "incoming": self.incoming,
            "coordinator": asdict(self.coordinator),
            "previous_seat": self.previous_seat.raw.decode(),
            "previous_switch": self.previous_switch,
            "roster_sha256": self.roster_digest,
            "roots": {seat: str(root) for seat, root in self.roots.items()},
            "baseline": self.baseline,
        }
        if self.kind == "assumed":
            data.update(
                kind=self.kind,
                outgoing_stopped_at=self.outgoing_stopped_at,
                watching_outgoing=list(self.watching_outgoing),
            )
            if self.supersedes is not None:
                data["supersedes"] = self.supersedes
        return _wire(data)


@dataclass(frozen=True)
class PlanEntry:
    id: str
    kind: str
    destination: str
    tag: str
    sha256: str
    repo: Path | None

    @property
    def key(self) -> tuple[str, str]:
        return self.tag, self.id

    @classmethod
    def parse(
        cls,
        obj: object,
        *,
        roots: Mapping[str, Path] | None = None,
        tags: set[str] | None = None,
    ) -> PlanEntry:
        data = _object(obj)
        required = {"id", "kind", "destination", "tag", "sha256"}
        _fields(data, required if roots is not None else required | {"repo"})
        identity = _string(data["id"])
        kind, destination, tag = (_string(data[key]) for key in ("kind", "destination", "tag"))
        if not identity.strip() or any(ord(character) < 32 for character in identity):
            raise SwitchError("invalid filing entry ID")
        if not re.fullmatch(TAG, tag) or (
            tags is not None
            and not any(tag == item or tag.startswith(item + " · ") for item in tags)
        ):
            raise SwitchError("filing tag does not match its switch and seat")
        repo = None
        if kind == "repo-file":
            _relative(destination)
            if roots is None:
                repo = Path(_string(data["repo"]))
            else:
                seat = tag.split(" · ")[1]
                repo = roots.get(seat)
            if repo is None or not repo.is_absolute():
                raise SwitchError("filing requirement has no frozen repository")
        elif kind == "external":
            url = urlsplit(destination)
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise SwitchError("external filing destination must be an HTTPS locator")
            if roots is None and data["repo"] is not None:
                raise SwitchError("external filing requirement unexpectedly has a repository")
        else:
            raise SwitchError("unknown filing destination kind")
        return cls(identity, kind, destination, tag, _digest(data["sha256"]), repo)

    def wire(self) -> Json:
        return {
            "id": self.id,
            "kind": self.kind,
            "destination": self.destination,
            "tag": self.tag,
            "sha256": self.sha256,
            "repo": str(self.repo) if self.repo is not None else None,
        }

    def evidence(self) -> dict[str, str]:
        return {
            "id": self.id,
            "tag": self.tag,
            "destination": self.destination,
            "sha256": self.sha256,
        }

    def verify_local(self) -> None:
        if self.repo is None:
            raise SwitchError("local proof is missing its frozen repository")
        if self.repo.resolve(strict=True) != self.repo:
            raise SwitchError("frozen repository now resolves elsewhere")
        try:
            path = (self.repo / self.destination).resolve(strict=True)
        except FileNotFoundError as error:
            raise SwitchError(f"missing local filing proof: {self.id}") from error
        if not path.is_relative_to(self.repo) or not path.is_file():
            raise SwitchError("local filing proof escapes its frozen repository")
        parts = path.read_bytes().split(b"\n")
        lines = [part + b"\n" for part in parts[:-1]] + [parts[-1]]
        line_text = [
            line.removesuffix(b"\r\n") if line.endswith(b"\r\n") else line.removesuffix(b"\n")
            for line in lines
        ]
        delimiters = [
            index for index, line in enumerate(line_text) if re.fullmatch(TAG.encode(), line)
        ]
        matches = []
        for offset, start in enumerate(delimiters):
            if line_text[start] != self.tag.encode():
                continue
            end = delimiters[offset + 1] if offset + 1 < len(delimiters) else len(lines)
            matches.append(b"".join(lines[start:end]))
        if len(matches) != 1 or _sha(matches[0]) != self.sha256:
            raise SwitchError(f"missing, duplicate or changed tagged filing proof: {self.id}")


def _relative(name: str) -> None:
    if "\\" in name or any(
        part in {"", ".", ".."} or any(ord(character) < 32 for character in part)
        for part in name.split("/")
    ):
        raise SwitchError("unsafe relative path")


def _unique_plan(entries: list[PlanEntry]) -> None:
    if len({entry.key for entry in entries}) != len(entries):
        raise SwitchError("duplicate filing requirement")


@dataclass(frozen=True)
class Release:
    digest: str
    body_digest: str
    planned: list[PlanEntry]
    legacy: set[str]
    inactive: dict[str, str] | None
    source_sha256: str | None
    source_bytes: int

    @classmethod
    def parse(cls, raw: bytes) -> Release:
        value = _object(_load(raw))
        _fields(
            value,
            {
                "sha256",
                "body_sha256",
                "plan",
                "legacy",
                "inactive",
                "source_sha256",
                "source_bytes",
            },
        )
        plan = [PlanEntry.parse(item) for item in _array(value["plan"])]
        _unique_plan(plan)
        legacy = {_string(item) for item in _array(value["legacy"])}
        if any(not re.fullmatch(TAG, item) for item in legacy):
            raise SwitchError("invalid legacy filing tag")
        inactive = None
        if value["inactive"] is not None:
            inactive = {
                _digest(identity): _string(stamp)
                for identity, stamp in _object(value["inactive"]).items()
            }
            for stamp in inactive.values():
                _time(stamp)
        digest = _digest(value["source_sha256"]) if value["source_sha256"] is not None else None
        return cls(
            _digest(value["sha256"]),
            _digest(value["body_sha256"]),
            plan,
            legacy,
            inactive,
            digest,
            _integer(value["source_bytes"]),
        )

    def wire(self) -> bytes:
        return _wire(
            {
                "sha256": self.digest,
                "body_sha256": self.body_digest,
                "plan": [entry.wire() for entry in self.planned],
                "legacy": sorted(self.legacy),
                "inactive": self.inactive,
                "source_sha256": self.source_sha256,
                "source_bytes": self.source_bytes,
            }
        )


def _seat_records(macp: Macp, agent: str, seat: str) -> list[dict[str, str]]:
    return [entry for entry in macp.seat_entries(agent, seat) if entry.get("test-only") != "true"]


def _inactive_records(
    macp: Macp,
    agent: str,
    seat: str,
    confirmed_at: str,
) -> dict[str, str]:
    confirmed = _time(confirmed_at, canonical=True)
    if confirmed > _now():
        raise SwitchError("inactive confirmation is in the future")
    observed = {}
    for entry in _seat_records(macp, agent, seat):
        token = entry.get("token", "")
        scanned = entry.get("last-scan", "")
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            raise SwitchError("invalid registration while checking inactivity")
        if _time(entry.get("started", "")) > confirmed or _time(scanned) > confirmed:
            raise InactiveVeto(f"{seat} registered or scanned after inactive confirmation")
        observed[_sha(token.encode())] = scanned
    return observed


def _activity(manager: Switches, agent: str) -> tuple[datetime, str] | None:
    name = f"activity/{agent}"
    try:
        raw = manager.read(name)
        if raw is None:
            return None
        marker = _object(_load(raw))
        _fields(marker, {"address", "at", "schema"})
        address = _string(marker["address"])
        if (
            not re.fullmatch(ADDRESS, address)
            or not address.startswith(agent + ":")
            or _integer(marker["schema"]) != ACTIVITY_SCHEMA
        ):
            raise SwitchError("invalid agent activity record")
        return _time(_string(marker["at"])), address
    except (SwitchError, OSError, UnicodeError, ValueError) as error:
        raise SwitchError(f"{name}: {error}") from error


def record_agent_activity(macp: Macp, address: str) -> None:
    """Durably record an authenticated non-watch write attempt under the registry lock."""
    if not re.fullmatch(ADDRESS, address):
        raise SwitchError("agent activity requires a named registration")
    agent = address.split(":", 1)[0]
    manager = Switches(macp)
    previous = _activity(manager, agent)
    now = _now()
    if previous is None or previous[0] < now:
        marker = _wire(
            {
                "address": address,
                "at": now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "schema": ACTIVITY_SCHEMA,
            }
        )
        _install(manager.path(f"activity/{agent}"), marker, macp.root, exclusive=previous is None)


def _stopped_names(agent: str, requested: list[str]) -> set[str]:
    names = set(requested)
    if len(names) != len(requested):
        raise SwitchError("repeated --stopped-session address")
    if any(not re.fullmatch(ADDRESS, name) or not name.startswith(agent + ":") for name in names):
        raise SwitchError("--stopped-session requires an exact outgoing named address")
    return names


def _outgoing_registrations(
    macp: Macp,
    agent: str,
    stopped_at: str,
    requested: list[str],
) -> tuple[dict[str, dict[str, str]], tuple[str, ...]]:
    """Check all outgoing roles. The ordinary registry listing skips malformed entries."""
    cutoff = _time(stopped_at, canonical=True)
    if cutoff > _now():
        raise SwitchError("outgoing stop confirmation is in the future")
    exceptions = _stopped_names(agent, requested)
    latest_write = _activity(Switches(macp), agent)
    quiet_tracking = latest_write is not None and latest_write[0] <= cutoff
    by_seat: dict[str, dict[str, str]] = {}
    names: set[str] = set()
    tolerated: list[str] = []
    blocked: list[str] = []
    for path in sorted(macp.registry.iterdir()):
        if not path.name.startswith(agent + "-"):
            continue
        record = macp.registry_entry(path)
        if record is None or record.get("agent") != agent or not record.get("name"):
            raise SwitchError("invalid outgoing registration")
        address = macp.named(record)
        if macp.record_path(address) != path:
            raise SwitchError("outgoing registration filename and name disagree")
        names.add(address)
        seat = record.get("seat", "")
        token = record.get("token", "")
        scanned = record.get("last-scan", "")
        if (
            not re.fullmatch(r"[a-f0-9]{32}", token)
            or (seat != "none" and not re.fullmatch(SEAT, seat))
            or not record.get("project")
            or record.get("test-only", "false") not in {"true", "false"}
        ):
            raise SwitchError("invalid outgoing registration")
        started_time = _time(record.get("started", ""))
        scanned_time = _time(scanned)
        if scanned_time < started_time:
            raise SwitchError("invalid outgoing registration: last-scan precedes start")
        if started_time > cutoff:
            blocked.append(address)
        elif scanned_time > cutoff:
            if address in exceptions and record.get("macp") == PROTOCOL_VERSION and quiet_tracking:
                tolerated.append(address)
            else:
                blocked.append(address)
        by_seat.setdefault(seat, {})[_sha(token.encode())] = scanned
    if exceptions - names:
        raise SwitchError("unknown outgoing --stopped-session address")
    issues = []
    if latest_write is not None and latest_write[0] > cutoff:
        issues.append(f"outgoing non-watch activity after stop confirmation: {latest_write[1]}")
    if blocked:
        issues.append(
            "outgoing registration started or scanned after stop confirmation: "
            + ", ".join(blocked)
        )
    if issues:
        raise SwitchError("; ".join(issues))
    return by_seat, tuple(tolerated)


@dataclass(frozen=True)
class Proposal:
    seat: Seat
    number: int
    current: int | None
    high_water: int
    roster: bytes
    changes: list[Change]
    archive: Archive | None = None


class Switches:
    def __init__(self, macp: Macp) -> None:
        self.macp = macp
        self.root = macp.root

    def path(self, name: str) -> Path:
        _relative(name)
        if self.root.is_symlink() or not self.root.is_dir():
            raise SwitchError("unsafe or missing MACP runtime root")
        result = self.root
        for part in name.split("/"):
            result = result / part
            if result.is_symlink():
                raise SwitchError(f"symlinked runtime path: {part}")
        return result

    def read(self, name: str) -> bytes | None:
        return _read(self.path(name))

    def require(self, name: str) -> bytes:
        return _required(self.path(name))

    def seat(self) -> Seat:
        return Seat.parse(self.require("seat"))

    def committed(self, seat: Seat, *, pending: bool = False) -> tuple[Guard, bytes | None]:
        raw = self.read(CONTROL)
        if raw is None:
            if seat.phase != "owner" and not pending:
                raise SwitchError("legacy in-flight switch requires reconciliation")
            return Guard(0, seat.number, None, seat, None, None, None), None
        control = Guard.parse(raw)
        if not pending and control.seat != seat:
            raise SwitchError("seat line differs from the committed switch state")
        return control, raw

    def pending(self) -> Journal | None:
        path = self.path(PENDING)
        if not path.exists():
            return None
        if not path.is_dir():
            raise SwitchError("invalid pending switch directory")
        return Journal.parse(self.require(f"{PENDING}/manifest.json"))

    def manifest(self, number: int) -> Manifest:
        manifest = Manifest.parse(self.require(f"switches/{number}/manifest.json"))
        if manifest.number != number:
            raise SwitchError("switch manifest number mismatch")
        return manifest

    def frozen(self, manifest: Manifest, *, active: bool = True) -> bytes:
        frozen = self.require(f"switches/{manifest.number}/roster")
        if _sha(frozen) != manifest.roster_digest or set(_roster(frozen, resolve=False)) != set(
            manifest.roots
        ):
            raise SwitchError("frozen roster snapshot does not match the switch")
        if active and self.require("roster") != frozen:
            raise SwitchError("roster drift: restore the frozen roster bytes before resuming")
        return frozen

    def active(self, seat: Seat, control: Guard) -> Manifest:
        if seat.phase == "owner" or control.current != seat.number:
            raise SwitchError("there is no guarded switch in progress")
        manifest = self.manifest(seat.number)
        if (
            manifest.kind != "cooperative"
            or manifest.outgoing != seat.outgoing
            or manifest.incoming != seat.incoming
            or (seat.phase == "releasing" and manifest.coordinator.seat != seat.coordinator)
        ):
            raise SwitchError("seat line and switch manifest disagree")
        self.frozen(manifest)
        return manifest

    def predecessor(self, manifest: Manifest, seat: str) -> bytes | None:
        expected = manifest.baseline[seat]
        prior = self.read(f"switches/{manifest.number}/baseline/{seat}.md")
        if (None if prior is None else _sha(prior)) != expected:
            raise SwitchError(f"damaged pre-release handover snapshot for {seat}")
        return prior

    def verify_set(self, manifest: Manifest) -> None:
        directory = self.path("handover")
        if directory.exists():
            if not directory.is_dir():
                raise SwitchError("invalid handover directory")
            extra = [
                item.name for item in directory.glob("*.md") if item.stem not in manifest.roots
            ]
            if extra:
                raise SwitchError("conflicting handover files outside the frozen roster")

    def release_record(
        self, manifest: Manifest, seat: str, *, check_activity: bool = True
    ) -> tuple[bytes, Release]:
        path = f"handover/{seat}.md"
        data = self.read(path)
        record = self.read(f"switches/{manifest.number}/releases/{seat}.json")
        if record is None:
            if data == self.predecessor(manifest, seat):
                raise SwitchError("missing")
            raise SwitchError("conflicting handover without published release metadata")
        if data is None:
            raise SwitchError("missing published handover")
        header = Header.parse(data)
        if (header.number, header.seat, header.outgoing, header.incoming) != (
            manifest.number,
            seat,
            manifest.outgoing,
            manifest.incoming,
        ):
            raise SwitchError("wrong switch number, seat or direction in handover")
        if manifest.kind == "assumed" and header.inactive != manifest.outgoing_stopped_at:
            raise SwitchError("assumed handover does not match the outgoing stop confirmation")
        value = Release.parse(record)
        if value.digest != _sha(data) or value.body_digest != _sha(data.partition(b"\n")[2]):
            raise SwitchError("handover content digest mismatch")
        if header.inactive:
            if value.inactive is None:
                raise SwitchError("inactive release has no registration snapshot")
            if check_activity:
                current = _inactive_records(self.macp, manifest.outgoing, seat, header.inactive)
                if any(
                    value.inactive.get(identity) != scanned for identity, scanned in current.items()
                ):
                    raise InactiveVeto(
                        "a new registration generation or scan invalidated inactivity"
                    )
        elif value.inactive is not None:
            raise SwitchError("working release has an unexpected inactive record")
        return data, value

    def states(self, manifest: Manifest, seats: list[str]) -> dict[str, str]:
        checked = {}
        for seat in seats:
            try:
                self.release_record(manifest, seat)
            except (SwitchError, OSError, UnicodeError) as error:
                checked[seat] = str(error)
            else:
                checked[seat] = "released"
        return checked

    def owner_releases(self, seat: Seat, control: Guard) -> dict[str, str]:
        if control.current is None:
            return {}
        manifest = self.manifest(control.current)
        self.frozen(manifest, active=False)
        self.verify_set(manifest)
        if manifest.incoming != seat.outgoing:
            raise SwitchError("guarded ownership and its switch manifest disagree")
        states = {}
        for name in sorted(manifest.roots):
            handover = self.read(f"handover/{name}.md")
            receipt = self.read(f"switches/{manifest.number}/receipts/{name}.json")
            if handover is not None:
                if receipt is not None:
                    raise SwitchError(f"{name} has both an outstanding handover and a receipt")
                self.release_record(manifest, name, check_activity=False)
                states[name] = "released"
                continue
            if receipt is None:
                raise SwitchError(f"{name} is missing its guarded handover and durable receipt")
            release = Release.parse(
                self.require(f"switches/{manifest.number}/releases/{name}.json")
            )
            filed = _object(_load(receipt))
            actor = Actor.parse(filed.get("actor"))
            if (
                _integer(filed.get("switch")) != manifest.number
                or filed.get("seat") != name
                or _digest(filed.get("handover_sha256")) != release.digest
                or (actor.agent, actor.seat) != (seat.outgoing, name)
                or not isinstance(filed.get("entries"), list)
            ):
                raise SwitchError(f"{name} has a conflicting guarded receipt")
            states[name] = "received"
        return states

    def verify_activity(self) -> None:
        for agent in ("claude", "codex"):
            _activity(self, agent)

    def describe(self) -> Json:
        info = _unknown_status()
        try:
            pending = self.pending()
            if pending is not None:
                info["pending"] = pending.id
            seat = self.seat()
            legacy = self.read(CONTROL) is None and seat.phase != "owner"
            control, _ = self.committed(seat, pending=pending is not None or legacy)
            info.update(revision=control.revision, seat=seat.line, switch=seat.number)
            self.verify_activity()
        except (SwitchError, OSError, UnicodeError, ValueError) as error:
            info["diagnostic"] = str(error)
            return info
        if pending is not None:
            info["diagnostic"] = "pending switch transaction; read-only until recovery"
            return info
        if legacy:
            info["diagnostic"] = "legacy in-flight switch requires reconciliation"
            return info
        try:
            if seat.phase == "owner":
                info["releases"] = self.owner_releases(seat, control)
                if control.current is not None:
                    manifest = self.manifest(control.current)
                    if manifest.kind == "assumed":
                        info["watching_outgoing"] = list(manifest.watching_outgoing)
            else:
                manifest = self.active(seat, control)
                self.verify_set(manifest)
                info["releases"] = self.states(manifest, list(manifest.roots))
        except (SwitchError, OSError, UnicodeError) as error:
            info["diagnostic"] = str(error)
        return info

    def check(self, seat_name: str | None) -> int:
        if self.pending() is not None:
            raise SwitchError("pending switch transaction; recover it before checking releases")
        seat = self.seat()
        control, _ = self.committed(seat)
        manifest = self.active(seat, control)
        self.verify_set(manifest)
        if seat_name is not None and seat_name not in manifest.roots:
            raise SwitchError("seat is absent from the frozen roster")
        seats = [seat_name] if seat_name is not None else list(manifest.roots)
        states = self.states(manifest, seats)
        print(json.dumps({"switch": seat.number, "releases": states}, sort_keys=True))
        return int(any(status != "released" for status in states.values()))

    def verify_all(self, manifest: Manifest) -> list[Change]:
        self.verify_set(manifest)
        errors = []
        only_activity = True
        for seat in manifest.roots:
            try:
                self.release_record(manifest, seat)
            except InactiveVeto as error:
                errors.append(f"{seat}: {error}")
            except (SwitchError, OSError, UnicodeError) as error:
                errors.append(f"{seat}: {error}")
                only_activity = False
        if errors:
            failure = InactiveVeto if only_activity else SwitchError
            raise failure("release check failed: " + "; ".join(errors))
        names = [f"switches/{manifest.number}/manifest.json", f"switches/{manifest.number}/roster"]
        for seat in manifest.roots:
            names.extend(
                (f"handover/{seat}.md", f"switches/{manifest.number}/releases/{seat}.json")
            )
        return [
            Change(name, data, data) for name in names if (data := self.require(name)) is not None
        ]

    def archive_exists(self, archive: Archive) -> bool:
        destination = self.path(archive.path)
        if not destination.exists():
            return False
        if not destination.is_dir():
            raise SwitchError("abort archive path is not a directory")
        files = {
            path.relative_to(destination).as_posix()
            for path in destination.rglob("*")
            if path.is_file() or path.is_symlink()
        }
        if files != set(archive.files) or any(
            self.read(f"{archive.path}/{name}") != data for name, data in archive.files.items()
        ):
            raise SwitchError("existing abort archive differs from the prepared archive")
        return True

    def publish_archive(self, archive: Archive) -> None:
        destination = self.path(archive.path)
        if self.archive_exists(archive):
            _fsync_dir(destination.parent)
            return
        _mkdir(destination.parent, self.root)
        staged = Path(tempfile.mkdtemp(prefix=".switch-archive-", dir=destination.parent))
        try:
            for name, data in archive.files.items():
                _install(staged / name, data, self.root, exclusive=True)
            _fsync_dir(staged)
            staged.rename(destination)
            _fsync_dir(destination.parent)
        finally:
            if staged.exists():
                shutil.rmtree(staged)
        _checkpoint(f"after-write:{archive.path}")

    def install_change(self, change: Change) -> None:
        path = self.path(change.name)
        current = _read(path)
        if current == change.after:
            if change.before != change.after and path.parent.exists():
                _fsync_dir(path.parent)
            return
        if current != change.before:
            raise SwitchError(f"unexpected third file state: {change.name}")
        if change.after is None:
            path.unlink()
            _fsync_dir(path.parent)
        else:
            _install(path, change.after, self.root, exclusive=change.before is None)
        _checkpoint(f"after-write:{change.name}")

    def validate_targets(self, journal: Journal) -> None:
        if self.require("roster") != journal.roster:
            raise SwitchError("roster drift prevents transaction recovery")
        for change in journal.changes:
            current = self.read(change.name)
            if current != change.before and current != change.after:
                raise SwitchError(f"unexpected third file state: {change.name}")

        if journal.archive:
            self.archive_exists(journal.archive)

    def verify_pending_receipt(self, journal: Journal) -> None:
        seat = journal.actor.seat
        receipt = journal.changes[0]
        if (
            receipt.name != f"switches/{journal.number}/receipts/{seat}.json"
            or receipt.after is None
        ):
            raise SwitchError("invalid pending receipt destination")
        if self.read(receipt.name) == receipt.after:
            return
        staged = _object(_load(receipt.after))
        staged.pop("actor", None)
        external_verified = staged.pop("external_verified", None)
        legacy_reviewed = staged.pop("legacy_reviewed", None)
        if type(external_verified) is not bool or type(legacy_reviewed) is not bool:
            raise SwitchError("invalid pending filing attestations")
        manifest = self.manifest(journal.number)
        release = Release.parse(self.require(f"switches/{journal.number}/releases/{seat}.json"))
        checked = _receipt(
            _wire(staged),
            manifest,
            journal.actor,
            release,
            external_verified=external_verified,
            legacy_reviewed=legacy_reviewed,
        )
        if checked != receipt.after:
            raise SwitchError("pending receipt disagrees with the verified handover or actor")

    def apply(self, journal: Journal, *, recovered_by: Actor | None = None) -> None:
        self.validate_targets(journal)
        if (
            journal.action in {"ready", "take-over"}
            and self.read(CONTROL) == journal.changes[-1].before
        ):
            self.verify_all(self.manifest(journal.number))
        if journal.action == "receive":
            self.verify_pending_receipt(journal)
        if recovered_by is not None:
            self.recovery_record(journal, recovered_by)
        if journal.archive:
            self.publish_archive(journal.archive)
        for change in journal.changes:
            if change.name in {"seat", CONTROL} and self.require("roster") != journal.roster:
                raise SwitchError("roster drift prevents committing the transition")
            self.install_change(change)
        self.clear_pending()

    def clear_pending(self) -> None:
        _checkpoint("before-clear")
        active = self.path(PENDING)
        with tempfile.TemporaryDirectory(prefix=".switch-cleared-", dir=active.parent) as retired:
            active.rename(Path(retired) / "record")
            _fsync_dir(active.parent)
            _checkpoint("after-clear")

    def prepare(self, journal: Journal) -> None:
        _checkpoint("before-prepare")
        record_agent_activity(self.macp, journal.actor.address)
        pending = self.path(PENDING)
        _mkdir(pending.parent, self.root)
        staged = Path(tempfile.mkdtemp(prefix=".switch-prepare-", dir=pending.parent))
        try:
            _install(staged / "manifest.json", journal.wire(), self.root, exclusive=True)
            _fsync_dir(staged)
            if pending.exists():
                raise SwitchError("a pending switch transaction already exists")
            staged.rename(pending)
            _fsync_dir(pending.parent)
        finally:
            if staged.exists():
                shutil.rmtree(staged)
        _checkpoint("after-prepare")
        self.apply(journal)

    def authorize(self, actor: Actor, roots: Mapping[str, Path], *, unique: bool = True) -> None:
        if actor.seat not in roots:
            raise SwitchError("actor seat is absent from the roster")
        active = []
        for record in _seat_records(self.macp, actor.agent, actor.seat):
            if _time(record.get("last-scan", "")) >= _now() - timedelta(hours=1):
                active.append(record)
        matching = [
            entry for entry in active if _sha(entry.get("token", "").encode()) == actor.generation
        ]
        if len(matching) != 1 or (unique and len(active) != 1):
            raise SwitchError("the seat does not have a unique verified working registration")
        project = Path(matching[0].get("project", "")).expanduser()
        if not project.is_absolute() or project.resolve(strict=True) != roots[actor.seat]:
            raise SwitchError("registration project does not match its roster repository")

    def coordinator(self, manifest: Manifest, actor: Actor) -> None:
        if actor != manifest.coordinator:
            raise SwitchError("operation requires the recorded outgoing coordinator")
        self.authorize(actor, manifest.roots, unique=False)

    def freeze_switch(
        self,
        actor: Actor,
        seat: Seat,
        control: Guard,
        incoming: str,
        stopped_at: str | None = None,
        watching: tuple[str, ...] = (),
        interrupted: Manifest | None = None,
    ) -> tuple[Manifest, bytes, dict[str, bytes | None], list[Change]]:
        changes: list[Change] = []
        if interrupted is None:
            self.owner_releases(seat, control)
            roster = self.require("roster")
            previous, previous_switch = seat, control.current
        else:
            self.verify_set(interrupted)
            roster = self.frozen(interrupted)
            previous, previous_switch = interrupted.previous_seat, interrupted.previous_switch
            prefix = f"switches/{interrupted.number}"
            frozen_manifest = self.require(f"{prefix}/manifest.json")
            changes.extend(
                (
                    Change(f"{prefix}/manifest.json", frozen_manifest, frozen_manifest),
                    Change(f"{prefix}/roster", roster, roster),
                )
            )
        roots = {name: value.repo for name, value in _roster(roster, resolve=True).items()}
        if interrupted is not None and roots != interrupted.roots:
            raise SwitchError("roster repositories changed since the interrupted release")
        self.authorize(actor, roots)
        if seat.coordinator is not None and seat.coordinator not in roots:
            raise SwitchError("prior coordinator is absent from the roster")
        baseline: dict[str, str | None] = {}
        bases: dict[str, bytes | None] = {}
        high_water = control.high_water
        for name in roots:
            data = self.read(f"handover/{name}.md")
            bases[name] = data
            baseline[name] = _sha(data) if data is not None else None
            if interrupted is not None:
                prefix = f"switches/{interrupted.number}"
                record_name = f"{prefix}/releases/{name}.json"
                record = self.read(record_name)
                prior = self.predecessor(interrupted, name)
                if record is not None:
                    self.release_record(interrupted, name)
                elif data != prior:
                    raise SwitchError(f"conflicting handover in interrupted release: {name}")
                changes.extend(
                    (
                        Change(record_name, record, record),
                        Change(f"{prefix}/baseline/{name}.md", prior, prior),
                    )
                )
            elif data is not None:
                header = Header.parse(data, legacy=True)
                if (
                    header.seat != name
                    or header.incoming != seat.outgoing
                    or header.number > seat.number
                ):
                    raise SwitchError(f"prior handover does not match stable seat {name}")
                high_water = max(high_water, header.number)
        number = high_water + 1
        manifest = Manifest(
            number,
            seat.outgoing,
            incoming,
            actor,
            previous,
            previous_switch,
            _sha(roster),
            roots,
            baseline,
            "assumed" if stopped_at is not None else "cooperative",
            stopped_at,
            watching,
            interrupted.number if interrupted is not None else None,
        )
        self.verify_set(manifest)
        if self.path(f"switches/{number}").exists():
            raise SwitchError("next switch number already has retained state")
        changes.extend(
            (
                Change(f"switches/{number}/roster", None, roster),
                Change(f"switches/{number}/manifest.json", None, manifest.wire()),
            )
        )
        for name, data in bases.items():
            if data is not None:
                changes.append(Change(f"switches/{number}/baseline/{name}.md", None, data))
        return manifest, roster, bases, changes

    def start(self, args: argparse.Namespace, actor: Actor, seat: Seat, control: Guard) -> Proposal:
        _confirmed(args)
        if seat.phase != "owner" or seat.outgoing != actor.agent:
            raise SwitchError("release requires the current stable owner")
        if args.to == actor.agent or args.coordinator != actor.seat:
            raise SwitchError("wrong release destination or coordinator seat")
        manifest, roster, bases, changes = self.freeze_switch(actor, seat, control, args.to)
        number = manifest.number
        changes.extend(Change(f"handover/{name}.md", data, data) for name, data in bases.items())
        after = _phase("releasing", number, actor.agent, args.to, actor.seat)
        return Proposal(after, number, number, number, roster, changes)

    def assume(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        body: bytes,
    ) -> Proposal:
        _confirmed(args)
        if (
            seat.phase not in {"owner", "releasing"}
            or seat.outgoing == actor.agent
            or (seat.phase == "releasing" and seat.incoming != actor.agent)
        ):
            raise SwitchError("assume requires the other owner or its matching releasing phase")
        interrupted = self.active(seat, control) if seat.phase == "releasing" else None
        if args.coordinator != actor.seat:
            raise SwitchError("wrong assumption coordinator seat")
        stopped_at = _string(args.outgoing_stopped_at)
        registrations, watching = _outgoing_registrations(
            self.macp,
            seat.outgoing,
            stopped_at,
            args.stopped_session,
        )
        manifest, roster, bases, changes = self.freeze_switch(
            actor,
            seat,
            control,
            actor.agent,
            stopped_at,
            watching,
            interrupted,
        )
        for name, prior in bases.items():
            changes.extend(
                self.render_handover(
                    manifest,
                    name,
                    prior,
                    body,
                    b"[]",
                    stopped_at,
                    registrations.get(name, {}),
                )
            )
        number = manifest.number
        after = _phase("owner", number, actor.agent, coordinator=actor.seat)
        archive = None
        if interrupted is not None:
            files = {
                f"handover/{name}.md": data for name, data in bases.items() if data is not None
            }
            archive = self.archive_switch(
                actor,
                seat,
                roster,
                files,
                [name for name, data in bases.items() if data is None],
                [],
                f"Interrupted cooperative release superseded by assumed switch {number}.",
                superseded_by=number,
            )
        return Proposal(after, number, number, number, roster, changes, archive)

    def handover_write(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        manifest: Manifest,
        inputs: Mapping[str, bytes],
    ) -> Proposal:
        if seat.phase != "releasing":
            raise SwitchError("handover write requires the releasing phase")
        target: str = args.seat
        if target not in manifest.roots:
            raise SwitchError("seat is absent from the frozen roster")
        path = f"handover/{target}.md"
        record_name = f"switches/{manifest.number}/releases/{target}.json"
        if self.read(record_name) is not None:
            raise SwitchError("a release already exists for this switch and seat")
        inactive = None
        confirmed_at: str | None = args.inactive_confirmed_at
        if confirmed_at is not None:
            _confirmed(args)
            self.coordinator(manifest, actor)
            inactive = _inactive_records(self.macp, manifest.outgoing, target, confirmed_at)
        else:
            if actor.agent != manifest.outgoing or actor.seat != target:
                raise SwitchError("only the working outgoing session may release its own seat")
            self.authorize(actor, manifest.roots, unique=actor != manifest.coordinator)
        prior = self.predecessor(manifest, target)
        if self.read(path) != prior:
            raise SwitchError("candidate conflicts with the frozen prior handover")
        changes = self.render_handover(
            manifest,
            target,
            prior,
            inputs["body_file"],
            inputs.get("filing_plan", b"[]"),
            confirmed_at,
            inactive,
        )
        return Proposal(
            seat, seat.number, control.current, control.high_water, self.frozen(manifest), changes
        )

    def render_handover(
        self,
        manifest: Manifest,
        target: str,
        prior: bytes | None,
        body: bytes,
        plan: bytes,
        confirmed_at: str | None,
        inactive: dict[str, str] | None,
    ) -> list[Change]:
        new_header = Header(
            manifest.number, target, manifest.outgoing, manifest.incoming, confirmed_at
        )
        body.decode("utf-8")
        if not body.strip():
            raise SwitchError("handover body must not be empty")
        planned = _plan(plan, manifest.roots, {new_header.tag})
        orig_digest = None
        orig_length = 0
        legacy: set[str] = set()
        if prior is not None:
            old = Header.parse(prior, legacy=True)
            orig_body = prior.partition(b"\n")[2]
            orig_digest, orig_length = _sha(orig_body), len(orig_body)
            marker = (
                f"## Unread from switch {old.number} ({old.outgoing} -> {old.incoming})\n".encode()
            )
            if not body.endswith((b"\n\n", b"\n\r\n")):
                body += b"\n" if body.endswith(b"\n") else b"\n\n"
            body = body + marker + orig_body
            record = self.read(f"switches/{old.number}/releases/{target}.json")
            if record is None:
                if self.path(f"switches/{old.number}").exists():
                    raise SwitchError("guarded prior handover is missing its filing plan")
                legacy.add(old.tag)
            else:
                inherited = Release.parse(record)
                if inherited.digest != _sha(prior):
                    raise SwitchError("prior handover does not match its recorded filing plan")
                planned.extend(inherited.planned)
                legacy = inherited.legacy
        _unique_plan(planned)
        rendered = new_header.line() + body
        release = Release(
            _sha(rendered), _sha(body), planned, legacy, inactive, orig_digest, orig_length
        )
        return [
            Change(f"handover/{target}.md", prior, rendered),
            Change(f"switches/{manifest.number}/releases/{target}.json", None, release.wire()),
        ]

    def ready_or_take_over(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        manifest: Manifest,
    ) -> Proposal:
        if args.action == "ready":
            if seat.phase != "releasing":
                raise SwitchError("ready requires the releasing phase")
            self.coordinator(manifest, actor)
            after = _phase("ready", seat.number, manifest.outgoing, manifest.incoming)
        else:
            _confirmed(args)
            if (
                seat.phase != "ready"
                or actor.agent != manifest.incoming
                or actor.seat != args.coordinator
            ):
                raise SwitchError(
                    "take-over requires the incoming coordinator and matching ready phase"
                )
            self.authorize(actor, manifest.roots)
            after = _phase("owner", seat.number, manifest.incoming, coordinator=actor.seat)
        changes = self.verify_all(manifest)
        return Proposal(
            after, seat.number, control.current, control.high_water, self.frozen(manifest), changes
        )

    def receive(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        inputs: Mapping[str, bytes],
    ) -> Proposal:
        if seat.phase != "owner" or actor.agent != seat.outgoing or actor.seat != args.seat:
            raise SwitchError("handover receive requires the working session of the current owner")
        if control.current != seat.number:
            raise SwitchError("cannot receive without a committed guarded switch")
        manifest = self.manifest(seat.number)
        if manifest.incoming != seat.outgoing:
            raise SwitchError("handover is not addressed to the current owner")
        self.frozen(manifest, active=False)
        roster = self.require("roster")
        live = _roster(roster, resolve=True)
        if actor.seat not in live or live[actor.seat].repo != manifest.roots.get(actor.seat):
            raise SwitchError("seat repository changed since the handover was written")
        self.authorize(actor, manifest.roots)
        # Registry inactivity is a pre-takeover guard. After ownership is recorded,
        # the original outgoing session's registry activity cannot invalidate a receipt.
        name = f"handover/{actor.seat}.md"
        raw, release = self.release_record(manifest, actor.seat, check_activity=False)
        evidence = _receipt(
            inputs.get("receipt_file"),
            manifest,
            actor,
            release,
            external_verified=args.external_verified,
            legacy_reviewed=args.legacy_reviewed,
        )
        destination = f"switches/{seat.number}/receipts/{actor.seat}.json"
        prior_receipt = self.read(destination)
        if prior_receipt is not None and prior_receipt != evidence:
            raise SwitchError("conflicting receipt; handover retained")
        changes = [Change(destination, prior_receipt, evidence), Change(name, raw, None)]
        return Proposal(seat, seat.number, control.current, control.high_water, roster, changes)

    def abort(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        manifest: Manifest,
        inputs: Mapping[str, bytes],
    ) -> Proposal:
        _confirmed(args)
        self.coordinator(manifest, actor)
        reason = inputs["reason_file"].decode("utf-8").strip()
        if not reason:
            raise SwitchError("abort requires a nonempty reason")
        roster = self.frozen(manifest)
        files: dict[str, bytes] = {}
        changes: list[Change] = []
        absent = []
        preserved = []
        directory = self.path("handover")
        if directory.exists() and not directory.is_dir():
            raise SwitchError("invalid handover directory")
        for path in sorted(directory.glob("*.md")):
            if not re.fullmatch(SEAT, path.stem):
                raise SwitchError("invalid handover filename in abort evidence")
            relative = f"handover/{path.name}"
            if path.stem not in manifest.roots:
                files[relative] = self.require(relative)
                preserved.append(relative)
        for name in sorted(manifest.roots):
            relative = f"handover/{name}.md"
            current = self.read(relative)
            if current is None:
                absent.append(name)
            else:
                files[relative] = current
            prior = self.predecessor(manifest, name)
            if current is not None and current != prior:
                record = self.read(f"switches/{seat.number}/releases/{name}.json")
                if record is None:
                    if prior is not None:
                        raise SwitchError(f"cannot restore {name} over an unowned handover")
                    preserved.append(relative)
                    continue
                Release.parse(record)
            changes.append(Change(relative, current, prior))
        archive = self.archive_switch(actor, seat, roster, files, absent, preserved, reason)
        return Proposal(
            manifest.previous_seat,
            seat.number,
            manifest.previous_switch,
            control.high_water,
            roster,
            changes,
            archive,
        )

    def archive_switch(
        self,
        actor: Actor,
        seat: Seat,
        roster: bytes,
        handovers: dict[str, bytes],
        absent: list[str],
        preserved: list[str],
        reason: str,
        *,
        superseded_by: int | None = None,
    ) -> Archive:
        files = {
            **handovers,
            "seat": seat.raw,
            "roster": roster,
            "reason.txt": (reason + "\n").encode(),
        }
        evidence = {
            "switch": seat.number,
            "actor": actor.address,
            "seat": actor.seat,
            "at": _stamp(),
            "absent_handovers": sorted(absent),
            "preserved_handovers": sorted(preserved),
            "sha256": {name: _sha(data) for name, data in files.items()},
        }
        if superseded_by is not None:
            evidence["superseded_by"] = superseded_by
        files["manifest.json"] = _wire(evidence)
        index = 1
        while self.path(f"archive/switch-{seat.number}-abort-{index}").exists():
            index += 1
        return Archive(f"archive/switch-{seat.number}-abort-{index}", files)

    def replace_coordinator(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        manifest: Manifest,
    ) -> Proposal:
        _confirmed(args)
        if actor.agent != manifest.outgoing or actor.seat != manifest.coordinator.seat:
            raise SwitchError("replacement must be from the outgoing agent and recorded seat")
        self.authorize(actor, manifest.roots, unique=False)
        if actor == manifest.coordinator:
            raise SwitchError("registration is already the recorded coordinator")
        name = f"switches/{seat.number}/manifest.json"
        previous = self.require(name)
        replacement = _object(_load(previous))
        replacement["coordinator"] = asdict(actor)
        return Proposal(
            seat,
            seat.number,
            control.current,
            control.high_water,
            self.frozen(manifest),
            [Change(name, previous, _wire(replacement))],
        )

    def propose(
        self,
        args: argparse.Namespace,
        actor: Actor,
        seat: Seat,
        control: Guard,
        inputs: Mapping[str, bytes],
    ) -> Proposal:
        action: str = args.action
        if action == "release":
            return self.start(args, actor, seat, control)
        if action == "assume":
            return self.assume(args, actor, seat, control, inputs["body_file"])
        if args.switch != seat.number:
            raise SwitchError(f"switch number does not match current switch {seat.number}")
        if action == "receive":
            return self.receive(args, actor, seat, control, inputs)
        manifest = self.active(seat, control)
        if action == "write":
            return self.handover_write(args, actor, seat, control, manifest, inputs)
        if action in {"ready", "take-over"}:
            return self.ready_or_take_over(args, actor, seat, control, manifest)
        if action == "abort":
            return self.abort(args, actor, seat, control, manifest, inputs)
        if action == "replace-coordinator":
            return self.replace_coordinator(args, actor, seat, control, manifest)
        raise SwitchError("unknown guarded mutation")

    def recovery_record(self, journal: Journal, actor: Actor) -> None:
        name = f"switches/{journal.number}/recoveries/{journal.id}-{actor.generation}.json"
        data = _wire(
            {
                "transaction": journal.id,
                "operation": journal.action,
                "actor": asdict(actor),
            }
        )
        if (prior := self.read(name)) is None:
            _install(self.path(name), data, self.root, exclusive=True)
        elif prior != data:
            raise SwitchError("conflicting recovery actor record")

    def veto(self, number: int, identity: str) -> Json | None:
        raw = self.read(f"switches/{number}/vetoes/{identity}.json")
        if raw is None:
            return None
        record = _object(_load(raw))
        _fields(record, {"transaction", "operation", "actor", "original", "reason"})
        actor = Actor.parse(record["actor"])
        original = Actor.parse(record["original"])
        if (
            record["transaction"] != identity
            or record["operation"] not in {"ready", "take-over"}
            or not _string(record["reason"]).strip()
            or (actor.agent, actor.seat) != (original.agent, original.seat)
        ):
            raise SwitchError("invalid durable transition veto")
        return record

    def cancel_vetoed(self, journal: Journal, actor: Actor, reason: str | None) -> None:
        self.validate_targets(journal)
        if journal.action not in {"ready", "take-over"} or (
            self.read(CONTROL) != journal.changes[-1].before
        ):
            raise SwitchError("cannot roll back a committed or unrelated transition")
        name = f"switches/{journal.number}/vetoes/{journal.id}.json"
        record = self.veto(journal.number, journal.id)
        if record is not None and (
            record["operation"] != journal.action
            or Actor.parse(record["original"]) != journal.actor
        ):
            raise SwitchError("durable veto does not match the pending transition")
        if record is None and reason is None:
            raise SwitchError("missing durable transition veto")
        self.recovery_record(journal, actor)
        if record is None:
            _install(
                self.path(name),
                _wire(
                    {
                        "transaction": journal.id,
                        "operation": journal.action,
                        "actor": asdict(actor),
                        "original": asdict(journal.actor),
                        "reason": reason,
                    }
                ),
                self.root,
                exclusive=True,
            )
            _checkpoint(f"after-write:{name}")
        for change in reversed(journal.changes[:-1]):
            self.install_change(Change(change.name, change.after, change.before))
        self.clear_pending()

    def recover(self, args: argparse.Namespace, actor: Actor) -> str:
        _confirmed(args)
        identity = _string(args.transaction)
        if not re.fullmatch(r"[a-f0-9]{32}", identity):
            raise SwitchError("invalid pending transaction ID")
        pending = self.pending()
        if pending is None:
            control, _ = self.committed(self.seat())
            if (
                control.last_id == identity
                and control.last_actor is not None
                and (control.last_actor.agent, control.last_actor.seat) == (actor.agent, actor.seat)
            ):
                return "committed"
            for folder in sorted(self.path("switches").glob("*")):
                if not re.fullmatch(r"[1-9][0-9]*", folder.name):
                    continue
                veto = self.veto(int(folder.name), identity)
                if veto is not None:
                    original = Actor.parse(veto["original"])
                    if (original.agent, original.seat) == (actor.agent, actor.seat):
                        return "cancelled"
            raise SwitchError("no matching pending switch transaction")
        if pending.id != identity:
            raise SwitchError("pending transaction ID does not match")
        if (pending.actor.agent, pending.actor.seat) != (actor.agent, actor.seat):
            raise SwitchError("only the matching agent and seat role may recover this transaction")
        self.authorize(
            actor,
            {key: item.repo for key, item in _roster(pending.roster, resolve=True).items()},
            unique=False,
        )
        record_agent_activity(self.macp, actor.address)
        if self.veto(pending.number, identity) is not None:
            self.cancel_vetoed(pending, actor, None)
            return "cancelled"
        try:
            self.apply(pending, recovered_by=actor)
        except InactiveVeto as error:
            self.cancel_vetoed(pending, actor, str(error))
            return "cancelled"
        return "committed"

    def mutate(self, args: argparse.Namespace) -> Json:
        if self.root.is_symlink() or self.macp.registry.is_symlink():
            raise SwitchError("symlinked runtime or registry directory")
        inputs = _inputs(args)
        with self.macp.locked():
            actor = _actor(self.macp, args.address, args.token)
            if args.action == "recover":
                outcome = self.recover(args, actor)
                return {**self.describe(), "recovery": outcome}
            if self.pending() is not None:
                raise SwitchError("pending switch transaction; use switch recover")
            seat = self.seat()
            control, control_raw = self.committed(seat)
            _reject_credentials(args.token, self.macp, inputs)
            intent = _intent(args, inputs)
            if args.expect_revision != control.revision:
                if (
                    args.expect_revision == control.revision - 1
                    and control.last_intent == intent
                    and control.last_actor == actor
                ):
                    return self.describe()
                raise SwitchError(f"stale revision: expected current revision {control.revision}")
            proposal = self.propose(args, actor, seat, control, inputs)
            identity = uuid.uuid4().hex
            revised = Guard(
                control.revision + 1,
                proposal.high_water,
                proposal.current,
                proposal.seat,
                intent,
                identity,
                actor,
            )
            changes = proposal.changes + [
                Change("seat", seat.raw, proposal.seat.raw),
                Change(CONTROL, control_raw, revised.wire()),
            ]
            self.prepare(
                Journal(
                    identity,
                    args.action,
                    actor,
                    proposal.number,
                    proposal.roster,
                    changes,
                    proposal.archive,
                )
            )
            return self.describe()


def _unknown_status(error: Exception | None = None) -> Json:
    info: Json = {"revision": None, "seat": None, "switch": None, "pending": None, "releases": {}}
    if error is not None:
        info["diagnostic"] = str(error)
    return info


def _plan(data: bytes, roots: Mapping[str, Path], tags: set[str]) -> list[PlanEntry]:
    entries = [PlanEntry.parse(item, roots=roots, tags=tags) for item in _array(_load(data))]
    _unique_plan(entries)
    return entries


def _receipt(
    proof_file: bytes | None,
    manifest: Manifest,
    actor: Actor,
    release: Release,
    *,
    external_verified: bool,
    legacy_reviewed: bool,
) -> bytes:
    if proof_file is None:
        if release.planned or release.legacy:
            raise SwitchError("a receipt file with all required filing evidence is needed")
        supplied: Json = {
            "switch": manifest.number,
            "seat": actor.seat,
            "handover_sha256": release.digest,
            "entries": [],
        }
    else:
        supplied = _object(_load(proof_file))
    _fields(supplied, {"switch", "seat", "handover_sha256", "entries"}, optional={"legacy_plan"})
    if (
        _integer(supplied["switch"]),
        _string(supplied["seat"]),
        _digest(supplied["handover_sha256"]),
    ) != (
        manifest.number,
        actor.seat,
        release.digest,
    ):
        raise SwitchError("receipt does not match the verified handover")
    expected = list(release.planned)
    if release.legacy:
        if not legacy_reviewed or "legacy_plan" not in supplied:
            raise SwitchError("legacy handover filing evidence and --legacy-reviewed are required")
        legacy_plan = [
            PlanEntry.parse(item, roots=manifest.roots, tags=release.legacy)
            for item in _array(supplied["legacy_plan"])
        ]
        expected.extend(legacy_plan)
    elif "legacy_plan" in supplied:
        raise SwitchError("receipt includes an unexpected legacy filing plan")
    _unique_plan(expected)
    proofs: dict[tuple[str, str], dict[str, str]] = {}
    for item in _array(supplied["entries"]):
        proof = _object(item)
        _fields(proof, {"id", "tag", "destination", "sha256"})
        canonical = {key: _string(value) for key, value in proof.items()}
        key = canonical["tag"], canonical["id"]
        if key in proofs:
            raise SwitchError("duplicate filing proof")
        proofs[key] = canonical
    if set(proofs) != {entry.key for entry in expected}:
        raise SwitchError("missing or unexpected filing evidence")
    for entry in expected:
        if proofs[entry.key] != entry.evidence():
            raise SwitchError("filing proof does not match its frozen plan")
        if entry.kind == "repo-file":
            entry.verify_local()
        elif not external_verified:
            raise SwitchError("external proof needs the receiver's --external-verified attestation")
    return _wire(
        {
            **supplied,
            "actor": asdict(actor),
            "external_verified": external_verified,
            "legacy_reviewed": legacy_reviewed,
        }
    )


def _inputs(args: argparse.Namespace) -> dict[str, bytes]:
    inputs = {}
    for field in ("body_file", "filing_plan", "receipt_file", "reason_file"):
        value = getattr(args, field, None)
        if value:
            inputs[field] = Path(value).read_bytes()
    return inputs


def _reject_credentials(token: str, macp: Macp, inputs: Mapping[str, bytes]) -> None:
    tokens = {
        token.encode(),
        *(entry["token"].encode() for _, entry in macp.records() if entry.get("token")),
    }
    if any(credential in payload for payload in inputs.values() for credential in tokens):
        raise SwitchError("an input contains a registration credential")


def _intent(args: argparse.Namespace, inputs: Mapping[str, bytes]) -> str:
    flags = {
        key: value
        for key, value in vars(args).items()
        if key
        not in {
            "token",
            "expect_revision",
            "body_file",
            "filing_plan",
            "receipt_file",
            "reason_file",
        }
    }
    return _sha(
        _wire({"flags": flags, "inputs": {key: _sha(value) for key, value in inputs.items()}})
    )


def _confirmed(args: argparse.Namespace) -> None:
    if not args.operator_confirmed:
        raise SwitchError("this operation requires --operator-confirmed")


def _seat_argument(value: str) -> str:
    if not re.fullmatch(SEAT, value):
        raise argparse.ArgumentTypeError("expected a roster seat")
    return value


def _revision_argument(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("expected a nonnegative revision")
    return int(value)


MUTATIONS = {
    "release",
    "assume",
    "write",
    "ready",
    "take-over",
    "receive",
    "abort",
    "replace-coordinator",
}


def add_commands(commands: argparse._SubParsersAction[ParserT]) -> None:
    """Extend the host CLI with the guarded command groups."""
    seat = commands.add_parser("seat").add_subparsers(dest="action", required=True)
    handover = commands.add_parser("handover").add_subparsers(dest="action", required=True)
    switch = commands.add_parser("switch").add_subparsers(dest="action", required=True)

    def mutation(
        group: argparse._SubParsersAction[ParserT],
        name: str,
        *,
        number: bool = True,
    ) -> ParserT:
        parser = group.add_parser(name)
        parser.add_argument("--as", dest="address", required=True)
        parser.add_argument("--token", required=True)
        parser.add_argument("--operator-confirmed", action="store_true")
        if name != "recover":
            parser.add_argument("--expect-revision", type=_revision_argument, required=True)
        if number:
            parser.add_argument("--switch", type=_revision_argument, required=True)
        return parser

    seat.add_parser("status").add_argument("--json", action="store_true")
    release = mutation(seat, "release", number=False)
    release.add_argument("--to", choices=["claude", "codex"], required=True)
    release.add_argument("--coordinator", type=_seat_argument, required=True)
    assume = mutation(seat, "assume", number=False)
    assume.add_argument("--coordinator", type=_seat_argument, required=True)
    assume.add_argument("--outgoing-stopped-at", required=True)
    assume.add_argument("--stopped-session", action="append", default=[])
    assume.add_argument("--body-file", required=True)
    mutation(seat, "ready")
    mutation(seat, "take-over").add_argument("--coordinator", type=_seat_argument, required=True)
    write = mutation(handover, "write")
    write.add_argument("seat", type=_seat_argument)
    write.add_argument("--body-file", required=True)
    write.add_argument("--filing-plan")
    write.add_argument("--inactive-confirmed-at")
    handover.add_parser("check").add_argument("seat", nargs="?", type=_seat_argument)
    receive = mutation(handover, "receive")
    receive.add_argument("seat", type=_seat_argument)
    receive.add_argument("--receipt-file")
    receive.add_argument("--external-verified", action="store_true")
    receive.add_argument("--legacy-reviewed", action="store_true")
    mutation(switch, "abort").add_argument("--reason-file", required=True)
    mutation(switch, "recover", number=False).add_argument("--transaction", required=True)
    mutation(switch, "replace-coordinator")


def run(macp: Macp, args: argparse.Namespace) -> int:
    manager = Switches(macp)
    if args.action == "check":
        with shared_lock(macp):
            return manager.check(args.seat)
    if args.action == "status":
        try:
            with shared_lock(macp):
                status = manager.describe()
        except (SwitchError, OSError, UnicodeError, ValueError) as error:
            status = _unknown_status(error)
        print(json.dumps(status, ensure_ascii=False, sort_keys=True))
        return 0
    print(json.dumps(manager.mutate(args), ensure_ascii=False, sort_keys=True))
    return 0


def who_diagnostic(macp: Macp) -> str | None:
    """Return a read-only diagnosis if guarded state cannot safely be used."""
    manager = Switches(macp)
    try:
        if manager.read(CONTROL) is None and manager.pending() is None:
            manager.verify_activity()
            return None  # Preserve readable 1.0/1.1 ownership status.
        status = manager.describe()
        diagnosis = status.get("diagnostic")
        if diagnosis:
            return f"Unclear: {diagnosis}. Read-only."
        releases = _object(status["releases"])
        line = _string(status["seat"])
        allowed = {"released"}
        if line.startswith("releasing: "):
            allowed.add("missing")
        elif line.startswith("owner: "):
            allowed.add("received")
        if any(value not in allowed for value in releases.values()):
            return "Unclear: a guarded handover is invalid. Read-only."
    except (SwitchError, OSError, UnicodeError, ValueError) as error:
        return f"Unclear: {error}. Read-only."
    return None
