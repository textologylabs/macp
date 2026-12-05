"""Manage MACP messages, session registrations, and message routing."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, NoReturn

from macp import (
    PROTOCOL_VERSION,
    WIRE_VERSION,
    __version__,
    claude_session,
    codex_session,
    kiro_session,
    orphans,
    registry,
    routing,
    session_ids,
)
from macp.host import host_identity
from macp.session_ids import (
    AGENT,
    AGENTS,
    LEGACY_AGENT,
    HostBinding,
    Reservation,
    SessionIdError,
    TitleObservation,
)
from macp.storage import KEY as PROJECT_KEY
from macp.storage import LEGACY_ADDRESS, Actor, StorageError
from macp.storage import load as load_json

LEGACY_SEAT = r"[A-Z0-9]{1,8}"
SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
CANONICAL = session_ids.CANONICAL_ADDRESS
ADDRESS = rf"(?:{CANONICAL}|{AGENT})"
LEGACY_STORED_ADDRESS = rf"{LEGACY_AGENT}(?:\.{LEGACY_SEAT}|:{SLUG})?"
STORED_ADDRESS = rf"(?:{ADDRESS}|{LEGACY_STORED_ADDRESS})"
STAMP = r"[0-9]{8}T[0-9]{6}Z"
OPENERS = {"request", "question"}
TYPES = OPENERS | {"ack", "progress", "answer", "close"}
WATCH_NOTICE = "Stopped watching messages. Type 'check messages' to resume."
POLL_SECONDS = 5.0
OPENING_HEADER_LIMIT = 64 * 1024
RETIRED_THREAD_SUFFIX = ".macp21-reserved.tmp"
INBOX_STAGE_PREFIX = ".macp-21-"

Record = dict[str, str]
Event = dict[str, str | int | bool | None]


class Refused(Exception):
    """A command could not safely perform the requested action."""


class Displaced(Refused):
    """A newer registration has the session's name."""

    def __init__(self, message: str, reason: str = "name") -> None:
        super().__init__(message)
        self.reason = reason


def now() -> datetime:
    return datetime.now(timezone.utc)


def utc(moment: datetime, *, precise: bool = False) -> str:
    return moment.isoformat(timespec="microseconds" if precise else "seconds").replace(
        "+00:00", "Z"
    )


def read_utc(value: str | None) -> datetime:
    if not value or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?Z",
        value,
    ):
        raise Refused("expected a UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise Refused("invalid UTC timestamp") from error


def version(value: str) -> tuple[int, ...]:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value):
        raise Refused("invalid MACP protocol version")
    parts = list(map(int, value.split(".")))
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def checked_slug(value: str) -> str:
    if len(value) > 40 or value == "claimed-by" or not re.fullmatch(SLUG, value):
        raise Refused("expected a kebab-case name or topic of at most 40 characters")
    return value


def slug_title(title: str) -> str:
    return checked_slug(re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-"))


def checked_address(value: str, *, stored: bool = False) -> str:
    if not re.fullmatch(STORED_ADDRESS if stored else ADDRESS, value):
        if stored:
            raise Refused("expected a valid stored MACP address")
        raise Refused("expected a canonical MACP session ID or bare agent")
    if stored and ":" in value:
        checked_slug(value.split(":", 1)[1])
    return value


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def prepare_directory(path: Path) -> None:
    if path.is_symlink():
        raise Refused(f"unsafe MACP directory: {path.name}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def agent_of(address: str) -> str:
    return re.split(r"[.:]", address, maxsplit=1)[0]


def single_line(value: str, label: str) -> str:
    if value.splitlines() != [value] or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise Refused(f"{label} must be a nonempty single line")
    return value


def read_fields(header: str) -> Record:
    fields = {}
    for line in header.splitlines():
        key, separator, value = line.partition(":")
        if not separator or key in fields:
            raise Refused("invalid or duplicate header field")
        fields[key] = value.strip()
    return fields


def load_legacy_aliases(record: Record) -> tuple[str, ...]:
    if "aliases" not in record:
        return ()
    try:
        value = json.loads(record["aliases"])
        if not isinstance(value, list) or not all(
            isinstance(item, str)
            and ":" in checked_address(item, stored=True)
            and agent_of(item) == record["agent"]
            for item in value
        ):
            raise Refused("invalid historical aliases")
        return tuple(value)
    except ValueError as error:
        raise Refused("invalid historical aliases") from error


@contextmanager
def open_regular(path: Path) -> Iterator[BinaryIO]:
    if path.is_symlink():
        raise Refused(f"expected a regular file: {path.name}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"expected a regular file: {path.name}")
        with os.fdopen(fd, "rb", closefd=False) as input_file:
            yield input_file
    finally:
        os.close(fd)


def read_regular(path: Path) -> str:
    with open_regular(path) as input_file:
        return input_file.read().decode()


class OverviewHeaderLimit(Exception):
    """The display budget ended before the header separator or EOF."""


def read_header(path: Path, *, overview: bool = False) -> bytes:
    with open_regular(path) as input_file:
        lines = []
        remaining = OPENING_HEADER_LIMIT
        while remaining and (line := input_file.readline(remaining)):
            lines.append(line)
            if line in {b"\n", b"\r\n"}:
                break
            remaining -= len(line)
        if (
            overview
            and remaining == 0
            and os.fstat(input_file.fileno()).st_size > OPENING_HEADER_LIMIT
        ):
            raise OverviewHeaderLimit
        return b"".join(lines)


def write_atomic(
    path: Path, contents: str, *, exclusive: bool = False, durable: bool = False
) -> None:
    """Publish a flushed file, without replacing an existing exclusive entry."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            try:
                output.write(contents)
                output.flush()
                os.fsync(output.fileno())
                output.close()
                if exclusive:
                    os.link(temporary, path)
                else:
                    temporary.rename(path)
                if durable:
                    os.fsync(directory)
            finally:
                # A legacy closer can move the folder while publication is in flight.
                try:
                    os.unlink(temporary.name, dir_fd=directory)
                except FileNotFoundError:
                    pass
    finally:
        os.close(directory)


@dataclass(frozen=True)
class Message:
    name: str
    sender: str
    recipient: str
    reference: str
    kind: str | None
    sent: datetime | None
    body: str
    macp: str
    complete: str | None = None
    next_by: datetime | None = None
    issue: str | None = None
    project: str | None = None
    sender_title: str | None = None
    recipient_title: str | None = None

    @classmethod
    def read(cls, path: Path, *, headers_only: bool = False) -> Message:
        name_sender, _ = message_name(path.name)
        macp = "1.0"
        body = ""
        project = None
        try:
            contents = (
                read_header(path, overview=True).decode() if headers_only else read_regular(path)
            )
            header, separator, body = contents.replace("\r\n", "\n").partition("\n\n")
            advertised = re.search(r"(?m)^MACP:[ \t]*([^\n]+)", header)
            if advertised:
                macp = advertised[1].strip()
            project_field = re.search(r"(?m)^Project:[ \t]*([^\n]*)", header)
            if project_field:
                project = project_field[1].strip()
            advertised_version = version(macp)
            if advertised_version < (2,):
                project = None
            if advertised_version > version(WIRE_VERSION):
                return cls(path.name, name_sender, "", "", None, None, body, macp, project=project)
            fields = read_fields(header)
            modern = advertised_version == (2, 1)
            sender = checked_address(fields.get("From", ""), stored=not modern)
            recipient = checked_address(fields.get("To", ""), stored=not modern)
            if modern and (":" not in sender or "__" not in path.name):
                raise Refused("2.1 messages require a canonical sender and typed filename")
            if sender != name_sender and (
                "__" in path.name or agent_of(sender) != agent_of(name_sender)
            ):
                raise Refused("message header and filename disagree about the sender")
            sent = read_utc(fields.get("Sent"))
        except FileNotFoundError:
            raise
        except (Refused, OSError, UnicodeError, ValueError) as error:
            return cls(
                path.name,
                name_sender,
                "",
                "",
                None,
                None,
                body,
                macp,
                issue=str(error),
                project=project,
            )
        reference = fields.get("Re", "")
        kind = fields.get("Type")
        issue = None
        if not separator or not reference or fields.get("Complete") not in {"true", "false"}:
            issue = "missing message body separator, Re, or valid Complete field"
        elif kind is None and macp != "1.0":
            issue = "missing Type field"
        elif kind is not None and (kind not in TYPES or fields["Complete"] != completion(kind)):
            issue = "Type and Complete fields disagree"
        if project is not None and not re.fullmatch(PROJECT_KEY, project):
            issue = "invalid Project key"
        sender_title = fields.get("From-Title") if modern else None
        recipient_title = fields.get("To-Title") if modern else None
        try:
            for title in (sender_title, recipient_title):
                if title is not None:
                    session_ids.normalize_title(title)
            if recipient_title is not None and ":" not in recipient:
                issue = "a bare recipient cannot carry a title snapshot"
        except SessionIdError:
            issue = "invalid title snapshot"
        try:
            next_by = read_utc(fields.get("Next-by")) if kind == "progress" else None
        except Refused:
            next_by = None
            issue = "progress requires a valid Next-by field"
        return cls(
            path.name,
            sender,
            recipient,
            reference,
            kind,
            sent,
            body,
            macp,
            fields.get("Complete"),
            next_by,
            issue,
            project,
            sender_title,
            recipient_title,
        )

    def is_reply(self, kind: str) -> bool:
        if self.issue:
            return False
        if self.kind == kind:
            return True
        # Legacy ACKs and closes have fixed markers. Other legacy prose is surfaced by watch.
        if self.kind is None:
            if kind == "ack":
                return self.complete == "false" and self.body.startswith("Received: ")
            if kind == "close":
                return self.complete == "true" and self.body.strip().endswith(
                    "Closed. No reply needed."
                )
        return False


def message_name(value: str) -> tuple[str, int]:
    match = re.fullmatch(rf"{STAMP}__({STORED_ADDRESS})__([1-9][0-9]*)\.md", value)
    if not match:
        match = re.fullmatch(rf"{STAMP}-({LEGACY_STORED_ADDRESS})-([1-9][0-9]*)\.md", value)
    if not match:
        raise Refused("invalid MACP message name")
    return checked_address(match[1], stored=True), int(match[2])


def completion(kind: str) -> str:
    return "false" if kind in {"ack", "progress"} else "true"


@dataclass(frozen=True)
class Thread:
    path: Path
    origin: str
    target: str
    legacy: bool
    closed: bool

    @classmethod
    def at(cls, path: Path) -> Thread:
        name = path.name
        closed = name.endswith(".closed")
        base = name.removesuffix(".closed")
        match = re.fullmatch(rf"{STAMP}__({STORED_ADDRESS})__({STORED_ADDRESS})__({SLUG})", base)
        legacy = match is None
        if legacy:
            # 1.0 addresses were bare agents or agent.SEAT. The topic can contain hyphens.
            old_address = rf"{LEGACY_AGENT}(?:\.{LEGACY_SEAT})?"
            match = re.fullmatch(rf"{STAMP}-({old_address})-to-({old_address})-({SLUG})", base)
        if not match:
            raise Refused("invalid MACP thread name")
        if not legacy:
            checked_slug(match[3])
        return cls(
            path,
            checked_address(match[1], stored=True),
            checked_address(match[2], stored=True),
            legacy,
            closed,
        )

    @property
    def seat_addressed(self) -> bool:
        return "." in self.origin or "." in self.target

    def opening_path(self) -> Path:
        stamp = self.path.name.partition("__")[0]
        return self.path / f"{stamp}__{self.origin}__1.md"

    def opening(self, *, headers_only: bool = False) -> Message | None:
        if self.legacy:
            return next(
                (
                    item
                    for item in self.messages(headers_only=headers_only)
                    if item.reference in {"—", "-"}
                ),
                None,
            )
        path = self.opening_path()
        if not os.path.lexists(path):
            return None
        return Message.read(path, headers_only=headers_only)

    def protocol(self, *, overview: bool = False) -> str:
        if self.legacy:
            opening = self.opening()
            return opening.macp if opening else ""
        path = self.opening_path()
        if not os.path.lexists(path):
            return ""
        advertised = {
            match[1].strip()
            for match in re.finditer(
                rb"(?m)^MACP:[ \t]*([^\r\n]*)", read_header(path, overview=overview)
            )
        }
        if not advertised:
            return "1.0"
        if len(advertised) != 1:
            raise Refused("contradictory protocol fields on the opening")
        return advertised.pop().decode("ascii")

    def require_modern_protocol(self) -> None:
        if self.legacy or not re.fullmatch(CANONICAL, self.origin) or self.protocol() != "2.1":
            raise Refused("current routing requires a 2.1 opening")

    def modern_opening(self, *, headers_only: bool = False) -> Message:
        self.require_modern_protocol()
        opening = self.opening(headers_only=headers_only)
        if opening is None:
            raise Refused("current routing requires a 2.1 opening")
        if opening.issue:
            raise Refused(f"invalid 2.1 thread opening: {opening.issue}")
        if (
            self.legacy
            or not re.fullmatch(CANONICAL, self.origin)
            or not re.fullmatch(ADDRESS, self.target)
            or self.origin == self.target
            or opening.macp != "2.1"
            or opening.kind != "request"
            or opening.reference != "—"
            or opening.sender != self.origin
            or opening.recipient != self.target
        ):
            raise Refused("invalid 2.1 thread opening")
        return opening

    def project(self, messages: list[Message]) -> str | None:
        if self.legacy or self.seat_addressed:
            return None
        opening = next(
            (item for item in messages if message_name(item.name) == (self.origin, 1)), None
        )
        key = opening.project if opening else None
        if (
            opening is not None
            and key is not None
            and (opening.issue or version(opening.macp) > version(WIRE_VERSION))
        ):
            raise Refused("invalid repository association on the opening message")
        if any(item.project is not None and item.project != key for item in messages):
            raise Refused("message Project key differs from the opening message")
        return key

    def messages(self, *, headers_only: bool = False) -> list[Message]:
        messages = []
        with os.scandir(self.path) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.name.startswith(".") or not entry.name.endswith(".md"):
                    continue
                try:
                    message = Message.read(Path(entry.path), headers_only=headers_only)
                except (FileNotFoundError, Refused, UnicodeError):
                    # A malformed filename or unreadable header cannot identify a peer.
                    continue
                if self.includes_sender(message.sender):
                    messages.append(message)
        return messages

    def modern_messages(self, *, headers_only: bool = False) -> list[Message]:
        opening = self.modern_opening(headers_only=headers_only)
        messages = self.messages(headers_only=headers_only)
        stored_names = {item.name for item in messages}
        result = []
        for item in messages:
            if item.name == opening.name:
                result.append(item)
                continue
            if version(item.macp) < (2, 1):
                # Historical text is outside current routing, even if its slug looks canonical.
                result.append(replace(item, body="", issue="historical message in a 2.1 thread"))
                continue
            if version(item.macp) == (2, 1) and not item.issue:
                recipient_valid = (
                    item.recipient == self.origin
                    if item.sender != self.origin
                    else item.recipient == self.target
                    or (":" not in self.target and agent_of(item.recipient) == self.target)
                )
                if (
                    not recipient_valid
                    or item.reference == item.name
                    or item.reference not in stored_names
                    or message_name(item.name)[1] == 1
                    and item.sender == self.origin
                ):
                    item = replace(item, issue="message conflicts with its thread routing")
            result.append(item)
        return result

    @property
    def topic(self) -> str:
        name = self.path.name.removesuffix(".closed")
        return name.split("-", 4)[-1] if self.legacy else name.rsplit("__", 1)[1]

    def summary(self) -> tuple[str, str | None, str | None]:
        """Inspect only typed headers. Historical prose has no reliable delivery state."""
        state = "closed" if self.closed else "historical"
        if self.legacy or not re.fullmatch(CANONICAL, self.origin):
            return state, None, None
        try:
            protocol = version(self.protocol(overview=True))
            if protocol != version(WIRE_VERSION):
                if protocol > version(WIRE_VERSION):
                    return "unsupported", None, None
                return state, None, None
            messages = self.modern_messages(headers_only=True)
            if any(version(item.macp) > version(WIRE_VERSION) for item in messages):
                return "unsupported", None, None
            if not messages or any(item.issue for item in messages):
                return "malformed", None, None
            # Wire timestamps have second precision. Files are published individually
            # under the registry lock; use their modification times to break ties.
            last = max(
                messages,
                key=lambda m: (
                    m.sent or datetime.min.replace(tzinfo=timezone.utc),
                    m.kind == "close",
                    (self.path / m.name).stat(follow_symlinks=False).st_mtime_ns,
                    message_name(m.name)[1],
                    m.name,
                ),
            )
            if not self.closed:
                state = (
                    "closing" if closing_message(self, messages) else pending_state(self, messages)
                )
            return state, last.kind, utc(last.sent) if last.sent else None
        except OverviewHeaderLimit:
            return "header-too-large", None, None
        except (OSError, Refused, UnicodeError, ValueError):
            return "malformed", None, None

    def includes_sender(self, sender: str) -> bool:
        if self.legacy:
            return agent_of(sender) in {agent_of(self.origin), agent_of(self.target)}
        return sender in {self.origin, self.target} or self.target == agent_of(sender)

    def initiator(self, messages: list[Message]) -> str:
        if self.legacy:
            for message in messages:
                if message.reference in {"—", "-"} and agent_of(message.sender) == agent_of(
                    self.origin
                ):
                    return message.sender
        return self.origin

    def claim(self) -> tuple[str, str | None, datetime | None] | None:
        path = self.path / "claimed-by"
        if not path.exists() and not path.is_symlink():
            return None
        claim = read_regular(path).strip()
        parts = claim.split()
        if len(parts) == 4 and re.fullmatch(CANONICAL, parts[0]):
            if not re.fullmatch(PROJECT_KEY, parts[1]) or not re.fullmatch(
                r"[1-9][0-9]*", parts[2]
            ):
                raise Refused("thread has invalid claim evidence")
            return parts[0], parts[1], read_utc(parts[3])
        if len(parts) == 3:
            try:
                return checked_address(parts[0], stored=True), parts[1], read_utc(parts[2])
            except Refused:
                pass
        if self.legacy:
            return claim, None, None
        raise Refused("thread has an invalid claim")

    def claim_epoch(self) -> int | None:
        path = self.path / "claimed-by"
        if not os.path.lexists(path):
            return None
        parts = read_regular(path).split()
        if len(parts) == 4 and self.claim() is not None:
            return int(parts[2])
        return None


@dataclass(frozen=True)
class WatchCursor:
    generation: str
    delivered: set[str]
    timers: dict[str, str]

    @classmethod
    def read(cls, path: Path) -> WatchCursor | None:
        if not path.exists() and not path.is_symlink():
            return None
        try:
            data = json.loads(read_regular(path))
        except json.JSONDecodeError as error:
            raise Refused("watch state is not valid JSON") from error
        if isinstance(data, dict):
            if data.keys() == {"token", "timers"}:
                # Old state did not record delivery. Nothing in it can seed the cursor.
                return None
            if data.keys() == {"schema", "generation", "delivered", "timers"}:
                schema, generation = data["schema"], data["generation"]
                delivered, timers = data["delivered"], data["timers"]
                if (
                    type(schema) is int
                    and schema == 1
                    and isinstance(generation, str)
                    and re.fullmatch(r"[a-f0-9]{64}", generation)
                    and isinstance(delivered, list)
                    and all(isinstance(item, str) for item in delivered)
                    and isinstance(timers, dict)
                    and all(isinstance(value, str) for value in timers.values())
                ):
                    return cls(generation, set(delivered), timers)
        raise Refused("watch state has malformed fields or an unsupported schema")

    def write(self, path: Path) -> None:
        fields = {
            "schema": 1,
            "generation": self.generation,
            "delivered": sorted(self.delivered),
            "timers": self.timers,
        }
        write_atomic(path, json.dumps(fields, sort_keys=True) + "\n")


@dataclass(frozen=True)
class WatchPoll:
    registration: str
    scanned_at: str
    events: list[Event]
    timers: dict[str, str]
    cursor: WatchCursor | None


class Macp:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.registry = root / "agent-sessions"
        self.inbox = root / "messages"
        self.slots = self.registry / "2.1"
        self.state = root / "state" / "2.1"

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Keep registry comparisons and message mutations in one short transaction."""
        prepare_directory(self.registry)
        directory = os.open(self.registry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        marker = self.registry / ".lock"
        end = time.monotonic() + 11
        try:
            while True:
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    try:
                        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    except FileExistsError:
                        if time.time() - marker.lstat().st_mtime > 10:
                            marker.unlink()
                        fcntl.flock(directory, fcntl.LOCK_UN)
                    else:
                        os.close(descriptor)
                        try:
                            yield
                        finally:
                            marker.unlink(missing_ok=True)
                        return
                if time.monotonic() >= end:
                    raise Refused("MACP registry is locked")
                time.sleep(0.05)
        finally:
            os.close(directory)

    def legacy_records(self) -> list[tuple[Path, Record]]:
        if self.registry.is_symlink():
            raise Refused("unsafe historical registry directory")
        if not self.registry.exists():
            return []
        records = []
        for path in sorted(self.registry.iterdir()):
            if path.name.startswith(".") or path.name == "2.1":
                continue
            agent, separator, slug = path.name.partition("-")
            if agent not in {"claude", "codex"} or not separator:
                raise Refused(f"unrecognized historical registry slot: {path.name}")
            try:
                checked_slug(slug)
                record = read_fields(read_regular(path))
                if record.get("agent") != agent or not record.get("name"):
                    raise Refused("historical registry filename and agent disagree")
                if (
                    self.legacy_record_path(record.get("storage", self.legacy_named(record)))
                    != path
                ):
                    raise Refused("historical registry filename and storage address disagree")
            except (Refused, UnicodeError, ValueError) as error:
                raise Refused(f"invalid historical registry slot: {path.name}") from error
            records.append((path, record))
        return records

    @staticmethod
    def legacy_named(record: Record) -> str:
        return record["agent"] + ":" + slug_title(record["name"])

    def legacy_record_path(self, address: str) -> Path:
        if not re.fullmatch(LEGACY_ADDRESS, checked_address(address, stored=True)):
            raise Refused("historical lookup requires a 2.0 named address")
        return self.registry / address.replace(":", "-", 1)

    def current_legacy(self, address: str, token: str) -> Record:
        self.legacy_record_path(address)
        found = []
        for _, row in self.legacy_records():
            if row["agent"] != agent_of(address) or version(row.get("macp", "1.0")) != (2,):
                continue
            aliases = load_legacy_aliases(row)
            if self.registration_live(row) and (
                self.legacy_named(row) == address or address in aliases
            ):
                found.append(row)
        if len(found) != 1 or not secrets.compare_digest(
            found[0].get("token", "").encode(), token.encode()
        ):
            raise Displaced("historical operator registration is missing, stale, or displaced")
        return found[0]

    def records(self) -> list[tuple[Path, Record]]:
        if self.slots.is_symlink():
            raise Refused("unsafe 2.1 registry directory")
        if not self.slots.exists():
            return []
        records = []
        for path in sorted(self.slots.iterdir()):
            if not re.fullmatch(rf"{AGENT}-[a-f0-9]{{32}}\.json", path.name):
                continue
            try:
                row = self.registry_entry(path)
            except (Refused, StorageError, UnicodeError, SessionIdError):
                continue
            if row is not None:
                records.append((path, row))
        return records

    @staticmethod
    def named(record: Record) -> str:
        if "address" in record:
            return session_ids.checked_address(record["address"])
        return Macp.legacy_named(record)

    def record_path(self, address: str) -> Path:
        canonical = session_ids.checked_address(address)
        return self.slots / (canonical.replace(":", "-", 1) + ".json")

    def record_file(self, record: Record) -> Path:
        if "address" not in record:
            return self.legacy_record_path(record.get("storage", self.legacy_named(record)))
        return self.record_path(self.named(record))

    @staticmethod
    def registration_live(record: Record, moment: datetime | None = None) -> bool:
        if "host-ended" in record:
            return False
        try:
            return (moment or now()) - read_utc(record.get("last-scan")) <= timedelta(hours=1)
        except Refused:
            return False

    def registry_entry(self, path: Path, *, allow_newer: bool = False) -> Record | None:
        if self.slots.is_symlink() or path.parent != self.slots:
            raise Refused("unsafe 2.1 registry directory")
        if not os.path.lexists(path):
            return None
        value = load_json(read_regular(path).encode())
        record: Record = {key: item for key, item in value.items() if isinstance(item, str)}
        if record.keys() != value.keys() or not {
            "address",
            "agent",
            "name",
            "macp",
            "started",
            "last-scan",
            "liveness",
            "generation",
            "token",
            "test-only",
        }.issubset(record):
            raise Refused("invalid 2.1 registry fields")
        address = self.named(record)
        if (
            self.record_path(address) != path
            or record["agent"] != agent_of(address)
            or not re.fullmatch(r"[1-9][0-9]*", record["liveness"])
            or not re.fullmatch(r"[0-9a-f]{32}", record["token"])
            or record["generation"] != fingerprint(record["token"])
            or record["test-only"] not in {"true", "false"}
            or session_ids.normalize_title(record["name"])[0] != record["name"]
            or read_utc(record["last-scan"]) < read_utc(record["started"])
        ):
            raise Refused("invalid 2.1 registration")
        if "host-ended" in record:
            read_utc(record["host-ended"])
        if version(record["macp"]) != (2, 1) and not (
            allow_newer and version(record["macp"]) > (2, 1)
        ):
            raise Refused("unsupported registry protocol")
        return record

    def find_registration(
        self, address: str, *, allow_newer: bool = False
    ) -> tuple[Path, Record] | None:
        path = self.record_path(address)
        record = self.registry_entry(path, allow_newer=allow_newer)
        if record is None:
            return None
        reservation = session_ids.read_reservation(self.root, address)
        if reservation is None or reservation.status in {"retired", "displaced"}:
            return None
        record["name"] = reservation.title
        return path, record

    def current(
        self, address: str, token: str, *, allow_ended: bool = False, allow_stale: bool = False
    ) -> Record:
        self.require_current()
        found = self.find_registration(address, allow_newer=True)
        record = found[1] if found else None
        if not record or not secrets.compare_digest(record["token"].encode(), token.encode()):
            raise Displaced(f"registration for {address} is missing or displaced")
        if version(record["macp"]) > (2, 1):
            raise Displaced(f"registration for {address} uses a newer MACP version")
        if not allow_ended and "host-ended" in record:
            raise Displaced(f"host ended for {address}; register a new generation", "host")
        if not allow_stale and not allow_ended and not self.registration_live(record):
            raise Displaced(f"registration for {address} is idle; renew it before acting", "idle")
        return record

    def thread_actor(self, address: str, token: str) -> Actor:
        registration = registry.Registration.parse(address, self.current(address, token))
        if not registration.live(now()):
            raise Refused("thread disposition requires a live messaging participant")
        return registration.actor

    def current_watch_record(
        self, address: str, token: str, *, allow_ended: bool = False
    ) -> Record:
        return self.current(address, token, allow_stale=True, allow_ended=allow_ended)

    def require_current(self) -> None:
        if routing.mode(self.root) != "current":
            raise Refused("2.1 routing is not initialized; inspect macp routing status")

    def write_record(self, path: Path, record: Record) -> None:
        prepare_directory(self.slots)
        if path.parent != self.slots or path.is_symlink():
            raise Refused("unsafe 2.1 registry slot")
        write_atomic(path, json.dumps(record, sort_keys=True) + "\n", durable=True)

    @staticmethod
    def refresh_liveness(record: Record, moment: datetime | None = None) -> None:
        moment = moment or now()
        epoch = record["liveness"]
        started = read_utc(record["started"])
        last_scan = read_utc(record["last-scan"])
        if moment - last_scan > timedelta(hours=1):
            epoch = str(int(epoch) + 1)
        record["liveness"] = epoch
        record["last-scan"] = utc(max(moment, started, last_scan), precise=True)

    @staticmethod
    def observe_title(binding: HostBinding) -> TitleObservation | None:
        if binding.agent == "codex":
            return codex_session.observe_title(binding)
        if binding.agent == "claude":
            return claude_session.observe_title(binding)
        return None

    def apply_observation(self, snapshot: Reservation, observation: TitleObservation) -> None:
        reservation = session_ids.read_reservation(self.root, snapshot.address)
        if (
            reservation is None
            or reservation != snapshot
            or reservation.status in {"retired", "displaced"}
            or not observation.newer_than(reservation.observation)
        ):
            return
        if self.route_status(reservation.address) not in {"live", "idle"}:
            return
        title, _ = session_ids.normalize_title(observation.title)
        session_ids.write_reservation(
            self.root, replace(reservation, title=title, observation=observation)
        )

    def observe_actor(self, address: str, token: str, *, allow_stale: bool = False) -> None:
        with self.locked():
            self.current(address, token, allow_stale=allow_stale)
            reservation = session_ids.read_reservation(self.root, address)
        if reservation is None or reservation.binding is None:
            return
        observation = self.observe_title(reservation.binding)
        if observation is not None:
            with self.locked():
                self.current(address, token, allow_stale=allow_stale)
                self.apply_observation(reservation, observation)

    def observe_recipients(self, agent: str | None) -> list[tuple[Reservation, TitleObservation]]:
        with self.locked():
            self.require_current()
            reservations = []
            for route in session_ids.reservations(self.root, agent=agent):
                if route.binding is None:
                    continue
                try:
                    if self.route_status(route.address) in {"live", "idle"}:
                        reservations.append(route)
                except (Refused, StorageError, UnicodeError, SessionIdError):
                    # Bad registration state affects this route, not other known titles.
                    continue
        return [
            (row, found)
            for row in reservations
            if row.binding is not None and (found := self.observe_title(row.binding)) is not None
        ]

    def registration_binding(self, args: argparse.Namespace, directory: Path) -> HostBinding | None:
        if not args.detect_host and args.host_session is None:
            return None
        try:
            if args.address == "kiro":
                if args.kiro_session_start:
                    if sys.stdin.isatty():
                        raise Refused("--kiro-session-start requires Kiro CLI V3 hook input")
                    binding = kiro_session.calling_binding(session_start=sys.stdin.buffer)
                elif args.host_session is not None:
                    binding = kiro_session.calling_binding(host_session=args.host_session)
                else:
                    binding = kiro_session.calling_binding()
            elif args.address == "codex":
                binding = codex_session.calling_binding()
            else:
                binding = claude_session.calling_binding(directory)
        except kiro_session.SessionError as error:
            raise Refused(f"could not verify the Kiro CLI V3 terminal chat ({error})") from None
        except (codex_session.SessionError, claude_session.SessionError):
            if args.host_session is not None:
                raise Refused("the supplied host session could not be verified") from None
            return None
        # Kiro verifies the supplied ID in its native store and normalizes its sess_ prefix.
        if (
            args.address != "kiro"
            and args.host_session is not None
            and args.host_session != binding.host_id
        ):
            raise Refused("the supplied host session does not match the verified caller")
        return binding

    def hosted_reservation(self, binding: HostBinding) -> tuple[Reservation | None, HostBinding]:
        known = session_ids.find_binding(self.root, binding)
        if known is None:
            return None, binding
        saved = known.binding
        if saved is not None:
            if (
                saved.project is not None
                and binding.project is not None
                and binding.project != saved.project
            ):
                raise Refused("verified caller's native project differs from the reserved binding")
            if (
                saved.scope is not None
                and binding.scope is not None
                and binding.scope != saved.scope
            ):
                raise Refused(
                    "verified caller's native directory differs from the reserved binding"
                )
            binding = replace(
                binding,
                project=saved.project or binding.project,
                scope=saved.scope or binding.scope,
            )
        if known.status in {"retired", "displaced"}:
            raise Refused(f"route {known.address} has been {known.status}")
        prior = self.registry_entry(self.record_path(known.address))
        if prior is not None and self.registration_live(prior):
            raise Refused("a live hosted registration requires its existing token")
        return known, binding

    def register(self, args: argparse.Namespace) -> None:
        address: str = args.address
        if args.kiro_session_start and (
            address != "kiro" or not args.detect_host or args.token is not None
        ):
            raise Refused(
                "--kiro-session-start is only for new --as kiro --detect-host registrations"
            )
        if args.token is not None:
            if args.test_only or args.detect_host or args.host_session is not None:
                raise Refused("authenticated renewal changes only the title and last-scan")
            self.renew_registration(address, args.token, args.title)
            token = args.token
        else:
            if not re.fullmatch(AGENT, address):
                raise Refused("new registration requires --as with a bare agent")
            binding = self.registration_binding(args, Path.cwd())
            if address == "kiro" and binding is None:
                raise Refused(
                    "Kiro CLI V3 terminal registration requires a verified host session "
                    "via --detect-host or --host-session"
                )
            observation = None
            if binding is not None:
                with self.locked():
                    if routing.mode(self.root) == "legacy":
                        self.require_current()
                    _, binding = self.hosted_reservation(binding)
                observation = self.observe_title(binding)
            address, token = self.issue_registration(
                address, args.title, binding, observation, args.test_only
            )
        if args.json:
            print(json.dumps({"address": address, "token": token}))
        elif args.token is None:
            print(f"{address}\t{token}")

    def renew_registration(self, address: str, token: str, title: str | None) -> None:
        self.observe_actor(address, token, allow_stale=True)
        with self.locked():
            record = self.current(address, token, allow_stale=True)
            route = session_ids.read_reservation(self.root, address)
            assert route is not None
            if title is not None:
                display, _ = session_ids.normalize_title(title)
                session_ids.write_reservation(self.root, replace(route, title=display))
                record["name"] = display
            else:
                self.refresh_liveness(record)
            self.write_record(self.record_file(record), record)

    def issue_registration(
        self,
        agent: str,
        title: str | None,
        binding: HostBinding | None,
        observation: TitleObservation | None,
        test_only: bool,
    ) -> tuple[str, str]:
        with self.locked():
            mode = routing.mode(self.root)
            if mode == "legacy":
                self.require_current()
            known = None
            if binding is not None:
                known, verified = self.hosted_reservation(binding)
                if verified != binding:
                    observation = None
                    binding = verified
            watermark = known.observation if known is not None else None
            if observation is not None and observation.newer_than(watermark):
                watermark = observation
            else:
                observation = None
            if title is None:
                if observation is not None:
                    title = observation.title
                elif known is not None:
                    title = known.title
            if title is None:
                raise Refused("registration requires --title when no verified title is available")
            display, _ = session_ids.normalize_title(title)
            route = known or session_ids.allocate_reservation(
                self.root, agent, display, binding=binding, observation=observation
            )
            route = replace(
                route, title=display, status="live", binding=binding, observation=watermark
            )
            if mode == "empty":
                routing.bootstrap(self.root)
            stamp = utc(now(), precise=True)
            token = secrets.token_hex(16)
            record = {
                "address": route.address,
                "agent": agent,
                "name": display,
                "macp": WIRE_VERSION,
                "started": stamp,
                "last-scan": stamp,
                "liveness": "1",
                "generation": fingerprint(token),
                "token": token,
                "test-only": "true" if test_only else "false",
            }
            session_ids.write_reservation(self.root, route, exclusive=known is None)
            self.write_record(self.record_file(record), record)
            return route.address, token

    def unregister(self, args: argparse.Namespace) -> None:
        with self.locked():
            self.current(args.address, args.token, allow_ended=True)
            reservation = session_ids.read_reservation(self.root, args.address)
            assert reservation is not None
            session_ids.write_reservation(self.root, replace(reservation, status="retired"))

    def route_status(self, address: str) -> str:
        route = session_ids.read_reservation(self.root, address)
        if route is None:
            return "missing"
        if route.status in {"retired", "displaced"}:
            return route.status
        record = self.registry_entry(self.record_path(address))
        if record is None or "host-ended" in record:
            return "idle" if route.binding is not None else "displaced"
        return "live" if self.registration_live(record) else "idle"

    def sessions(self, args: argparse.Namespace) -> None:
        rows = []
        unsupported = {}
        if routing.mode(self.root) != "empty":
            with self.locked():
                self.require_current()
                for route in session_ids.reservations(self.root):
                    try:
                        state = self.route_status(route.address)
                    except Refused:
                        record = self.registry_entry(
                            self.record_path(route.address), allow_newer=True
                        )
                        if record is None or version(record["macp"]) <= version(WIRE_VERSION):
                            raise
                        state = "unsupported"
                        unsupported[route.address] = record["macp"]
                    rows.append(
                        {
                            "address": route.address,
                            "title": route.title,
                            "agent": agent_of(route.address),
                            "status": state,
                        }
                    )
        if args.json:
            print(json.dumps(rows))
            return
        print("Address\tTitle\tAgent\tStatus")
        for row in rows:
            columns = [row[key] for key in ("address", "title", "agent", "status")]
            if row["address"] in unsupported:
                columns[-1] += f" (MACP {unsupported[row['address']]})"
            print("\t".join(columns))

    def display_title(self, address: str) -> str | None:
        if not re.fullmatch(CANONICAL, address):
            return None
        try:
            return self.title_of(address)
        except (OSError, SessionIdError, StorageError):
            # An unreadable display label cannot change the route or hide its mail.
            return None

    def list_threads(self, args: argparse.Namespace) -> None:
        rows = []
        titles: dict[str, str | None] = {}
        with registry.read_locked(self):
            for thread in self.threads():
                if thread.closed and not args.closed:
                    continue
                state, last_type, last_at = thread.summary()
                # A historical slug may look identical to a current 32-hex route.
                # Only validated 2.1 message headers establish its identity.
                if last_type is not None:
                    for address in (thread.origin, thread.target):
                        if address not in titles:
                            titles[address] = self.display_title(address)
                rows.append(
                    {
                        "thread": thread.path.name,
                        "topic": thread.topic,
                        "opened_at": display_timestamp(thread.path.name),
                        "from": thread.origin,
                        "from_title": titles.get(thread.origin) if last_type else None,
                        "to": thread.target,
                        "to_title": titles.get(thread.target) if last_type else None,
                        "state": state,
                        "last_type": last_type,
                        "last_at": last_at,
                    }
                )
        rows.sort(
            key=lambda r: (r["last_at"] or r["opened_at"] or "", r["thread"] or ""), reverse=True
        )
        if args.json:
            print(json.dumps(rows))
            return
        print("Opened (UTC)\tTopic\tFrom\tTo\tState\tLast message (UTC)")
        for row in rows:
            origin = display_address(str(row["from"]), row["from_title"])
            target = display_address(str(row["to"]), row["to_title"])
            last = f"{row['last_type']} {row['last_at']}" if row["last_at"] else "—"
            print(f"{row['opened_at']}\t{row['topic']}\t{origin}\t{target}\t{row['state']}\t{last}")

    def matches(self, address: str, record: Record) -> bool:
        return address == self.named(record)

    def thread(self, name: str, *, closed: bool = False) -> Thread:
        if "/" in name or "\\" in name:
            raise Refused("invalid MACP thread name")
        if self.inbox.is_symlink():
            raise Refused("unsafe MACP messages directory")
        thread = Thread.at(self.inbox / name)
        if thread.closed != closed or thread.path.is_symlink() or not thread.path.is_dir():
            raise Refused("thread is closed or missing")
        return thread

    def threads(self) -> Iterator[Thread]:
        if self.inbox.is_symlink():
            raise Refused("unsafe MACP messages directory")
        if not self.inbox.is_dir():
            return
        for path in sorted(self.inbox.iterdir()):
            if path.is_symlink() or not path.is_dir():
                continue
            try:
                yield Thread.at(path)
            except Refused:
                continue

    def plausible_participant(self, thread: Thread, record: Record) -> bool:
        return bool(
            re.fullmatch(CANONICAL, thread.origin)
            and re.fullmatch(ADDRESS, thread.target)
            and (
                self.matches(thread.origin, record)
                or self.matches(thread.target, record)
                or thread.target == record["agent"]
            )
        )

    def potential_role(self, thread: Thread, record: Record) -> str | None:
        if self.matches(thread.origin, record):
            return "initiator"
        if self.matches(thread.target, record):
            return "recipient"
        if thread.target == record["agent"]:
            claim = thread.claim()
            if claim is None:
                return "unclaimed" if record.get("test-only") != "true" else None
            if self.matches_claim(thread, claim, record):
                return "recipient"
        return None

    def matches_claim(
        self, thread: Thread, claim: tuple[str, str | None, datetime | None], record: Record
    ) -> bool:
        return (
            self.matches(claim[0], record)
            and claim[1] == fingerprint(record["token"])
            and thread.claim_epoch() == int(record["liveness"])
        )

    def claim_target(self, thread: Thread) -> str:
        if ":" in thread.target:
            return thread.target
        claim = thread.claim()
        if claim is None:
            return thread.target
        if thread.claim_epoch() is None or agent_of(claim[0]) != thread.target:
            raise Refused("thread has incompatible claim evidence")
        return claim[0]

    def body(self, args: argparse.Namespace) -> str:
        return Path(args.body_file).read_text(encoding="utf-8").rstrip("\n")

    def require_message_route(self, thread: Thread) -> list[Message]:
        if orphans.blocks_thread(self.root, thread.path.name.removesuffix(".closed")):
            raise Refused("thread routing is blocked by an orphan disposition")
        return thread.modern_messages()

    def title_of(self, address: str) -> str | None:
        if ":" not in address:
            return None
        reservation = session_ids.read_reservation(self.root, address)
        return reservation.title if reservation else None

    def format_message(
        self,
        moment: datetime,
        sender: str,
        recipient: str,
        reference: str,
        kind: str,
        body: str,
        next_by: datetime | None = None,
        *,
        project: str | None = None,
        sender_title: str | None = None,
        recipient_title: str | None = None,
    ) -> str:
        fields = [
            ("From", sender),
            ("To", recipient),
            ("Re", reference),
            ("MACP", WIRE_VERSION),
            ("Type", kind),
            ("Complete", completion(kind)),
            ("Sent", utc(moment)),
        ]
        if sender_title is not None:
            fields.append(("From-Title", session_ids.normalize_title(sender_title)[0]))
        if recipient_title is not None:
            fields.append(("To-Title", session_ids.normalize_title(recipient_title)[0]))
        if next_by:
            fields.append(("Next-by", utc(next_by)))
        if project is not None:
            fields.append(("Project", project))
        return "".join(f"{key}: {value}\n" for key, value in fields) + "\n" + body + "\n"

    def open(self, args: argparse.Namespace) -> None:
        if args.to_agent and args.to_title is None:
            raise Refused("--to-agent requires --to-title")
        topic = checked_slug(args.topic)
        body = self.body(args)
        self.observe_actor(args.address, args.token)
        title_key = None
        if args.to_title is not None:
            _, title_key = session_ids.normalize_title(args.to_title)
        while True:
            observations = self.observe_recipients(args.to_agent) if title_key is not None else []
            with self.locked():
                record = self.current(args.address, args.token)
                sender = self.named(record)
                for reservation, observation in observations:
                    self.apply_observation(reservation, observation)
                target, state = self.resolve_target(args.to, title_key, args.to_agent)
                if target == sender:
                    raise Refused("a session cannot open a thread to itself")
                moment = now()
                stamp = moment.strftime("%Y%m%dT%H%M%SZ")
                name = f"{stamp}__{sender}__{target}__{topic}"
                prepare_directory(self.inbox)
                destination = self.inbox / name
                collision = orphans.blocks_thread(self.root, name) or any(
                    os.path.lexists(path)
                    for path in (
                        destination,
                        self.inbox / (name + ".closed"),
                        self.inbox / f".{name}{RETIRED_THREAD_SUFFIX}",
                    )
                )
                if not collision:
                    with tempfile.TemporaryDirectory(
                        prefix=INBOX_STAGE_PREFIX, dir=self.inbox
                    ) as staging:
                        path = Path(staging) / "thread"
                        path.mkdir()
                        message = f"{stamp}__{sender}__1.md"
                        write_atomic(
                            path / message,
                            self.format_message(
                                moment,
                                sender,
                                target,
                                "—",
                                "request",
                                body,
                                sender_title=record["name"],
                                recipient_title=self.title_of(target),
                            ),
                        )
                        path.rename(destination)
                    if args.json:
                        print(json.dumps({"thread": name, "address": target, "state": state}))
                    else:
                        print(name)
                        if state == "idle":
                            print(
                                f"MACP queued for idle session {self.title_of(target)!r} ({target})",
                                file=sys.stderr,
                            )
                    return
            time.sleep(1 - moment.microsecond / 1_000_000)

    def resolve_target(
        self, target: str | None, title_key: str | None, agent: str | None
    ) -> tuple[str, str]:
        if target is not None:
            checked_address(target)
            if ":" not in target:
                return target, "bare"
            state = self.route_status(target)
            if state not in {"live", "idle"}:
                raise Refused(f"route {target} is {state} and cannot receive new mail")
            return target, state
        matches = []
        for route in session_ids.reservations(self.root, agent=agent):
            if session_ids.normalize_title(route.title)[1] == title_key:
                state = self.route_status(route.address)
                if state in {"live", "idle"}:
                    matches.append((route, state))
        if len(matches) == 1:
            return matches[0][0].address, matches[0][1]
        if not matches:
            raise Refused("no queueable MACP session matches the title")
        labels = ", ".join(
            f"{route.title!r} ({route.address}, {state})" for route, state in matches
        )
        raise Refused(f"ambiguous title; use --to with a canonical ID: {labels}")

    def publish(
        self,
        thread: Thread,
        messages: list[Message],
        sender: str,
        recipient: str,
        reference: str,
        kind: str,
        body: str,
        next_by: datetime | None = None,
        *,
        project: str | None = None,
    ) -> str:
        count = (
            max(
                (
                    message_name(item.name)[1]
                    for item in messages
                    if message_name(item.name)[0] == sender
                ),
                default=0,
            )
            + 1
        )
        while True:
            moment = now()
            name = f"{moment.strftime('%Y%m%dT%H%M%SZ')}__{sender}__{count}.md"
            if not os.path.lexists(thread.path / name):
                try:
                    write_atomic(
                        thread.path / name,
                        self.format_message(
                            moment,
                            sender,
                            recipient,
                            reference,
                            kind,
                            body,
                            next_by,
                            project=project,
                            sender_title=self.title_of(sender),
                            recipient_title=self.title_of(recipient),
                        ),
                        exclusive=True,
                    )
                except FileExistsError:
                    pass
                else:
                    return name
            time.sleep(1 - moment.microsecond / 1_000_000)

    def send(self, args: argparse.Namespace) -> None:
        kind = "ack" if args.command == "ack" else args.type
        body = (
            f"Received: {single_line(args.text, 'ACK text')}" if kind == "ack" else self.body(args)
        )
        next_by = None
        if kind == "progress":
            next_by = read_utc(args.next_by).replace(microsecond=0)
            if next_by > now() + timedelta(minutes=30):
                raise Refused("progress deadline is more than 30 minutes ahead")
        elif kind != "ack" and args.next_by:
            raise Refused("--next-by is only valid for progress")
        message_name(args.re)

        with self.locked():
            record = self.current(args.address, args.token)
            thread = self.thread(args.thread)
            if not self.plausible_participant(thread, record):
                raise Refused("only a current thread participant may publish")
            thread.require_modern_protocol()
            role = self.potential_role(thread, record)
            if role not in {"initiator", "recipient"}:
                raise Refused("only a current thread participant may publish")
            messages = self.require_message_route(thread)
            if kind == "request" and role != "initiator":
                raise Refused(
                    "only the initiator may send a follow-up request; use question for a question back"
                )
            if kind == "question" and role != "recipient":
                raise Refused(
                    "only the recipient may send a question back; use request for a follow-up"
                )
            if closing_message(thread, messages):
                raise Refused("thread is closing")
            referenced = next((item for item in messages if item.name == args.re), None)
            if not referenced:
                raise Refused("referenced message is missing")
            if version(referenced.macp) != (2, 1):
                raise Refused("referenced message is outside 2.1 routing")
            if referenced.issue:
                raise Refused("referenced message has invalid routing evidence")
            initiator = thread.initiator(messages)
            own_message = side(thread, initiator, referenced.sender) == role
            if kind in {"ack", "answer", "progress", "question"} and (
                own_message or (referenced.kind not in OPENERS | {None} and not referenced.issue)
            ):
                raise Refused(f"{kind} must refer to the other participant's request")
            for item in messages:
                if item.reference != args.re or side(thread, initiator, item.sender) != role:
                    continue
                if kind == "ack" and item.is_reply("ack"):
                    return
                if item.kind == kind and item.body.rstrip("\n") == body and item.next_by == next_by:
                    return
                if kind == "answer" and item.is_reply("answer"):
                    raise Refused("request already has an answer")
            sender = self.named(record)
            recipient = initiator if role == "recipient" else self.claim_target(thread)
            project = thread.project(messages)
            print(
                self.publish(
                    thread,
                    messages,
                    sender,
                    recipient,
                    args.re,
                    kind,
                    body,
                    next_by,
                    project=project,
                )
            )

    def claim(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            thread = self.thread(args.thread)
            if (
                record.get("test-only") == "true"
                or thread.target != record["agent"]
                or self.matches(thread.origin, record)
            ):
                raise Refused("only an eligible session of the addressed agent may claim")
            thread.require_modern_protocol()
            claim = thread.claim()
            if claim and not self.matches_claim(thread, claim, record):
                raise Refused("thread is already claimed")
            messages = self.require_message_route(thread)
            if closing_message(thread, messages):
                raise Refused("thread is closing")
            if claim:
                return
            sender = self.named(record)
            evidence = f"{sender} {fingerprint(args.token)} {record['liveness']} {utc(now())}\n"
            thread.project(messages)
            write_atomic(thread.path / "claimed-by", evidence, exclusive=True, durable=True)

    def release_claim(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            thread = self.thread(args.thread)
            if not args.operator_confirmed or not self.matches(thread.origin, record):
                raise Refused(
                    "only the initiator may release a claim with the operator's confirmation"
                )
            messages = self.require_message_route(thread)
            if closing_message(thread, messages):
                raise Refused("thread is closing")
            path = thread.path / "claimed-by"
            if not os.path.lexists(path):
                return
            claim = thread.claim()
            if claim is None or thread.claim_epoch() is None or agent_of(claim[0]) != thread.target:
                raise Refused("thread has incompatible claim evidence")
            evidence = read_regular(path)
            digest = hashlib.sha256(evidence.encode()).hexdigest()
            if args.expect not in {evidence.strip(), digest}:
                raise Refused("current claim does not match --expect")
            thread.project(messages)
            path.unlink()

    def close(self, args: argparse.Namespace) -> None:
        body = self.body(args).rstrip()
        if not body.endswith("Closed. No reply needed."):
            body = (body + "\n\n" if body else "") + "Closed. No reply needed."
        with self.locked():
            record = self.current(args.address, args.token)
            if args.thread.endswith(".closed"):
                raise Refused("close takes the open thread name")
            closed_name = args.thread + ".closed"
            if "/" in closed_name or "\\" in closed_name:
                raise Refused("invalid MACP thread name")
            if os.path.lexists(self.inbox / closed_name):
                closed = self.thread(closed_name, closed=True)
                if not self.matches(closed.origin, record):
                    raise Refused("only the initiator may close the thread")
                self.require_message_route(closed)
                return
            thread = self.thread(args.thread)
            if not self.matches(thread.origin, record):
                raise Refused("only the initiator may close the thread")
            messages = self.require_message_route(thread)
            closing = closing_message(thread, messages)
            if closing is None:
                sender = self.named(record)
                opening = thread.modern_opening()
                recipient = self.claim_target(thread)
                project = thread.project(messages)
                self.publish(
                    thread,
                    messages,
                    sender,
                    recipient,
                    opening.name,
                    "close",
                    body,
                    project=project,
                )
            else:
                thread.project(messages)
            thread.path.rename(self.inbox / closed_name)

    def clean(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            moment = now()
            errors = []
            removed_threads: set[str] = set()
            cutoff = moment.timestamp() - timedelta(hours=24).total_seconds()
            self.check_watch_directory()
            inbox_temp = (
                rf"{re.escape(INBOX_STAGE_PREFIX)}[a-z0-9_]{{8}}"
                rf"|\.{STAMP}__{CANONICAL}__{ADDRESS}__{SLUG}{re.escape(RETIRED_THREAD_SUFFIX)}"
            )
            try:
                prune_temporary(self.inbox, cutoff, pattern=inbox_temp)
            except OSError as error:
                errors.append(f"{self.inbox.name}: {error.strerror}")
            for folder in (self.slots, self.state):
                try:
                    prune_temporary(folder, cutoff)
                except OSError as error:
                    errors.append(f"{folder.name}: {error.strerror}")
            for thread in self.threads():
                if not self.plausible_participant(thread, record):
                    continue
                try:
                    if thread.protocol() != "2.1":
                        continue
                except (OSError, Refused, UnicodeError) as error:
                    if self.matches(thread.origin, record) or self.matches(thread.target, record):
                        errors.append(f"{thread.path.name}: {error}")
                    continue
                try:
                    role = self.potential_role(thread, record)
                    if role is None or role == "unclaimed":
                        continue
                    if orphans.blocks_thread(self.root, thread.path.name.removesuffix(".closed")):
                        continue
                    messages = thread.modern_messages()
                    prune_temporary(thread.path, cutoff)
                    close = closing_message(thread, messages)
                    if not close or close.sent is None:
                        continue
                    if not thread.closed and role == "initiator":
                        if os.path.lexists(thread.path.with_name(thread.path.name + ".closed")):
                            raise Refused("closed destination already exists")
                        thread.project(messages)
                        thread.path.rename(thread.path.with_name(thread.path.name + ".closed"))
                    elif thread.closed and (
                        role == "recipient"
                        or (role == "initiator" and moment >= close.sent + timedelta(hours=1))
                    ):
                        thread.project(messages)
                        name = thread.path.name.removesuffix(".closed")
                        if not thread.legacy and name.partition("__")[0] >= moment.strftime(
                            "%Y%m%dT%H%M%SZ"
                        ):
                            # Keep a cleaned name from being reallocated in the same second.
                            reservation = self.inbox / f".{name}{RETIRED_THREAD_SUFFIX}"
                            if not os.path.lexists(reservation):
                                write_atomic(reservation, "", exclusive=True)
                        with tempfile.TemporaryDirectory(
                            prefix=INBOX_STAGE_PREFIX, dir=self.inbox
                        ) as staging:
                            thread.path.rename(Path(staging) / "thread")
                        removed_threads.add(name)
                except (OSError, Refused, StorageError, UnicodeError, SessionIdError) as error:
                    errors.append(f"{thread.path.name}: {error}")
            for path in self.state.glob("*.json"):
                try:
                    if not re.fullmatch(rf"{AGENT}-[a-f0-9]{{32}}", path.stem):
                        continue
                    if not (self.slots / path.name).exists() and path.lstat().st_mtime < cutoff:
                        path.unlink()
                    elif removed_threads:
                        self.prune_watch_cursor(path, removed_threads)
                except (OSError, Refused, UnicodeError) as error:
                    errors.append(f"{path.name}: {error}")
            try:
                self.prune_delivery_locks(cutoff)
            except OSError as error:
                errors.append(f"watch delivery locks: {error}")
            if errors:
                raise Refused(f"clean skipped {len(errors)} item(s): {errors[0]}")

    @staticmethod
    def prune_watch_cursor(path: Path, removed_threads: set[str]) -> None:
        cursor = WatchCursor.read(path)
        if cursor is None:
            return
        delivered = {
            event_id
            for event_id in cursor.delivered
            if event_thread(event_id) not in removed_threads
        }
        timers = {
            event_id: due
            for event_id, due in cursor.timers.items()
            if event_thread(event_id) not in removed_threads
        }
        updated = WatchCursor(cursor.generation, delivered, timers)
        if updated != cursor:
            updated.write(path)

    def scan(self, args: argparse.Namespace, generation: str) -> WatchPoll:
        with self.locked():
            record = self.current_watch_record(args.address, args.token)
            registry_path = self.record_file(record)
            self.refresh_liveness(record)
            scanned_at = record["last-scan"]
            self.write_record(registry_path, record)
            events: list[Event] = []
            timers: dict[str, str] = {}
            for thread in self.threads():
                if not self.plausible_participant(thread, record):
                    continue
                try:
                    wire_protocol = thread.protocol()
                    if not wire_protocol or version(wire_protocol) < (2, 1):
                        continue
                except (OSError, Refused, UnicodeError) as error:
                    if self.matches(thread.origin, record) or self.matches(thread.target, record):
                        events.append(event("error", thread.path.name, reason=str(error)))
                    continue
                try:
                    role = self.potential_role(thread, record)
                except (OSError, Refused, UnicodeError):
                    # Ambiguous bare-claim evidence cannot identify this registration.
                    continue
                if not role:
                    continue
                try:
                    if orphans.blocks_thread(self.root, thread.path.name.removesuffix(".closed")):
                        continue
                    self.scan_peer_protocol(thread, role, events)
                    if version(wire_protocol) > (2, 1):
                        events.append(
                            event(
                                "version",
                                thread.path.name,
                                thread.opening_path().name,
                                actual=wire_protocol,
                                source="message",
                            )
                        )
                        continue
                    try:
                        messages = thread.modern_messages()
                    except Refused as error:
                        events.append(
                            event(
                                "malformed",
                                thread.path.name,
                                thread.opening_path().name,
                                issue=str(error),
                            )
                        )
                        continue
                    self.scan_thread(thread, messages, role, events, timers)
                    if role != "unclaimed":
                        events.extend(orphans.events(self, record, thread))
                except (OSError, Refused, StorageError, UnicodeError, SessionIdError) as error:
                    events.append(event("error", thread.path.name, reason=str(error)))
            self.check_watch_directory()
            state_path = self.state / registry_path.name
            cursor = WatchCursor.read(state_path)
            if cursor is not None and cursor.generation != generation:
                cursor = None
            return WatchPoll(registry_path.name, scanned_at, events, timers, cursor)

    def scan_peer_protocol(self, thread: Thread, role: str, events: list[Event]) -> None:
        address = self.claim_target(thread) if role == "initiator" else thread.origin
        if ":" not in address:
            return
        match = self.find_registration(address, allow_newer=True)
        if match is not None and version(peer := match[1]["macp"]) > version(WIRE_VERSION):
            events.append(event("version", message=address, actual=peer, source="registry"))

    def check_watch_directory(self) -> None:
        if self.state.parent.is_symlink() or self.state.is_symlink():
            raise Refused("unsafe 2.1 watch-state directory")

    def save_watch_poll(
        self, args: argparse.Namespace, generation: str, poll: WatchPoll, delivered: set[str]
    ) -> None:
        with self.locked():
            record = self.current_watch_record(args.address, args.token)
            self.check_watch_directory()
            prepare_directory(self.state)
            registration = self.record_file(record).name
            path = self.state / registration
            cursor = WatchCursor.read(path)
            if cursor is not None and cursor.generation == generation:
                delivered = delivered | cursor.delivered
                same_poll = (
                    registration == poll.registration and record.get("last-scan") == poll.scanned_at
                )
                timers = poll.timers if same_poll else cursor.timers
            else:
                timers = poll.timers
            updated = WatchCursor(generation, delivered, timers)
            if updated != cursor:
                updated.write(path)

    @contextmanager
    def delivery_lock(self, generation: str) -> Iterator[bool]:
        """Serialize delivery for one generation without holding the registry lock."""
        self.check_watch_directory()
        prepare_directory(self.state)
        path = self.state / f".watch-{generation}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    def prune_delivery_locks(self, cutoff: float) -> None:
        registered = set()
        for _, record in self.records():
            try:
                found = self.find_registration(self.named(record))
            except (OSError, Refused, StorageError, UnicodeError, SessionIdError):
                continue
            if found is not None and "host-ended" not in found[1]:
                registered.add(found[1]["generation"])
        for path in self.state.glob(".watch-*.lock"):
            match = re.fullmatch(r"\.watch-([a-f0-9]{64})\.lock", path.name)
            if match and match[1] not in registered and path.lstat().st_mtime < cutoff:
                with self.delivery_lock(match[1]) as acquired:
                    if acquired:
                        path.unlink(missing_ok=True)

    @staticmethod
    def scan_thread(
        thread: Thread,
        messages: list[Message],
        role: str,
        events: list[Event],
        timers: dict[str, str],
    ) -> None:
        name = thread.path.name
        initiator = thread.initiator(messages)
        own_side = "initiator" if role == "initiator" else "recipient"
        closed = closing_message(thread, messages)
        if thread.closed:
            for item in messages:
                if version(item.macp) > version(WIRE_VERSION):
                    events.append(
                        event("version", name, item.name, actual=item.macp, source="message")
                    )
            if (
                closed
                and closed.sent is not None
                and (
                    role == "recipient"
                    or (role == "initiator" and now() >= closed.sent + timedelta(hours=1))
                )
            ):
                events.append(event("close", name, closed.name))
            return
        if closed:
            if role == "initiator":
                events.append(event("close", name, closed.name, stage="unfinished"))
            return

        replies: dict[str, list[Message]] = {}
        for item in messages:
            replies.setdefault(item.reference, []).append(item)
        for item in messages:
            own = side(thread, initiator, item.sender) == own_side
            if version(item.macp) > version(WIRE_VERSION):
                events.append(event("version", name, item.name, actual=item.macp, source="message"))
                continue
            if item.issue:
                replied = any(
                    not reply.issue and side(thread, initiator, reply.sender) == own_side
                    for reply in replies.get(item.name, [])
                )
                if not own and not replied:
                    events.append(event("malformed", name, item.name, issue=item.issue))
                continue
            if item.kind is None:
                if not own:
                    events.append(
                        event("untyped", name, item.name, macp=item.macp, issue=item.issue)
                    )
                continue
            if item.kind not in OPENERS:
                continue

            opposite = [
                reply
                for reply in replies.get(item.name, [])
                if not reply.issue
                and version(reply.macp) <= version(WIRE_VERSION)
                and side(thread, initiator, item.sender) != side(thread, initiator, reply.sender)
            ]
            ack = next((reply for reply in opposite if reply.is_reply("ack")), None)
            answer = next((reply for reply in opposite if reply.is_reply("answer")), None)
            if not own:
                if answer:
                    continue
                if ack:
                    events.append(
                        event("owed", name, item.name, claim_required=role == "unclaimed")
                    )
                else:
                    events.append(
                        event("request", name, item.name, claim_required=role == "unclaimed")
                    )
                continue

            for reply in [answer] if answer else opposite:
                if reply.kind in {"ack", "progress", "answer"}:
                    events.append(event("reply", name, reply.name, re=item.name, type=reply.kind))
            if answer:
                continue
            answers_to_questions = []
            for question in (reply for reply in opposite if reply.kind == "question"):
                answer_to_question = next(
                    (
                        reply
                        for reply in replies.get(question.name, [])
                        if reply.is_reply("answer")
                        and side(thread, initiator, reply.sender) == own_side
                    ),
                    None,
                )
                if answer_to_question is None:
                    break
                answers_to_questions.append(answer_to_question)
            else:
                scan_deadline(name, item, opposite, ack, answers_to_questions, events, timers)

    def print_watch_event(self, item: Event, args: argparse.Namespace) -> None:
        if not getattr(args, "human", False):
            print(json.dumps(item), flush=True)
            return
        text = str(item["event"])
        if item.get("type"):
            text += " " + str(item["type"])
        message = str(item.get("message", ""))
        if item.get("thread"):
            thread = Thread.at(Path(str(item["thread"])))
            origin, target = thread.origin, thread.target
            if message:
                sender, _ = message_name(message)
                if sender != origin:
                    origin, target = sender, origin
            text += (
                f"  {thread.topic}  {display_address(origin, self.display_title(origin))}"
                f" → {display_address(target, self.display_title(target))}"
            )
        elif re.fullmatch(CANONICAL, message):
            text += "  " + display_address(message, self.display_title(message))
        for flag in ("replay", "claim_required"):
            if item.get(flag):
                text += "  " + flag.replace("_", " ")
        if item.get("stage") == "unfinished":
            text += "  unfinished"
        for key in ("notice", "reason", "issue", "due", "actual"):
            if item.get(key):
                text += "  " + "".join(c if c.isprintable() else " " for c in str(item[key]))
        print(f"{utc(now())}  {text}", flush=True)

    def watch_poll(self, args: argparse.Namespace, generation: str, first: bool) -> bool | None:
        # Observe the exact participant outside the writer lock, before allocating cursor state.
        self.observe_actor(args.address, args.token, allow_stale=True)
        with self.delivery_lock(generation) as acquired:
            if not acquired:
                return None
            poll = self.scan(args, generation)
            known = poll.cursor.delivered if poll.cursor is not None else set()
            emitted: set[str] = set()
            fresh: set[str] = set()
            for item in poll.events:
                event_id = str(item["id"])
                if event_id in emitted:
                    continue
                if event_id not in known:
                    fresh.add(event_id)
                elif first and unresolved_event(item):
                    item = {**item, "replay": True}
                else:
                    continue
                self.print_watch_event(item, args)
                emitted.add(event_id)
            if fresh or poll.cursor is None or poll.cursor.timers != poll.timers:
                # The registry lock is free while stdout may block. Only flushed IDs reach disk.
                self.save_watch_poll(args, generation, poll, fresh)
            return bool(fresh)

    def end_watch_host(self, args: argparse.Namespace) -> None:
        with self.locked():
            try:
                record = self.current_watch_record(args.address, args.token, allow_ended=True)
            except Displaced:
                return
            if "host-ended" not in record:
                record["host-ended"] = utc(now())
                self.write_record(self.record_file(record), record)
                reservation = session_ids.read_reservation(self.root, args.address)
                assert reservation is not None
                status = "idle" if reservation.binding else "displaced"
                session_ids.write_reservation(self.root, replace(reservation, status=status))

    def watch(self, args: argparse.Namespace) -> int:
        host_pid: int | None = args.host_pid
        minutes: float = args.minutes
        opt_in = host_pid is not None or args.until_event
        end = None if host_pid is not None else time.monotonic() + minutes * 60
        generation = fingerprint(args.token)
        host_started: tuple[int, ...] | None = None
        first_poll = True
        while True:
            try:
                if host_pid is not None:
                    current = host_identity(host_pid)
                    if current is None or (host_started is not None and current != host_started):
                        if host_started is not None:
                            self.end_watch_host(args)
                        self.print_watch_event(event("host-exited", pid=host_pid), args)
                        return 4
                    host_started = current
                fresh = self.watch_poll(args, generation, first_poll)
                if fresh is not None:
                    first_poll = False
            except BrokenPipeError:
                raise
            except Displaced as error:
                self.print_watch_event(
                    event(
                        "displaced", message=args.address, reason=error.reason, detail=str(error)
                    ),
                    args,
                )
                return 1
            except (OSError, Refused, StorageError, UnicodeError, ValueError) as error:
                self.print_watch_event(
                    event("error", message=args.address, reason=str(error)), args
                )
                return 3 if opt_in else 1
            if args.until_event and fresh:
                return 0
            remaining = None if end is None else end - time.monotonic()
            if remaining is not None and remaining <= 0:
                self.print_watch_event(event("timeout", notice=WATCH_NOTICE), args)
                return 124 if opt_in else 0
            time.sleep(POLL_SECONDS if remaining is None else min(POLL_SECONDS, remaining))


def display_address(address: str, title: str | None) -> str:
    if not re.fullmatch(CANONICAL, address):
        return address
    agent, identity = address.split(":")
    short = f"{agent}:{identity[:8]}…"
    return f"{title} ({short})" if title else short


def display_timestamp(name: str) -> str:
    stamp = name[:16]
    return f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:]}"


def pending_state(thread: Thread, messages: list[Message]) -> str:
    """An unanswered opener needs an ACK or an answer even if newer asks have settled."""
    replies: dict[str, set[str | None]] = {}
    by_name = {m.name: m for m in messages}
    for reply in messages:
        request = by_name.get(reply.reference)
        if request and (request.sender == thread.origin) != (reply.sender == thread.origin):
            replies.setdefault(request.name, set()).add(reply.kind)
    state = "open"
    for request in messages:
        if request.kind in OPENERS:
            kinds = replies.get(request.name, set())
            if "answer" not in kinds:
                if "ack" not in kinds:
                    return "awaiting-ack"
                state = "awaiting-answer"
    return state


def side(thread: Thread, initiator: str, address: str) -> str:
    if address == initiator:
        return "initiator"
    if (
        thread.legacy
        and agent_of(initiator) != agent_of(thread.target)
        and agent_of(address) == agent_of(initiator)
    ):
        return "initiator"
    return "recipient"


def closing_message(thread: Thread, messages: list[Message]) -> Message | None:
    initiator = thread.initiator(messages)
    return next(
        (
            item
            for item in reversed(messages)
            if item.is_reply("close")
            and item.sent
            and side(thread, initiator, item.sender) == "initiator"
        ),
        None,
    )


def event(
    kind: str,
    thread: str = "",
    message: str = "",
    *,
    stage: str | None = None,
    **fields: str | int | bool | None,
) -> Event:
    parts = [thread, message, kind]
    if stage:
        parts.append(stage)
    if kind in {"version", "malformed", "untyped"} or (kind == "error" and thread):
        evidence = json.dumps(fields, sort_keys=True).encode()
        parts.append(hashlib.sha256(evidence).hexdigest())
    result = {"event": kind, "id": "/".join(parts), **fields}
    if stage:
        result["stage"] = stage
    if thread:
        result["thread"] = thread
    if message:
        result["message"] = message
    return result


def event_thread(event_id: str) -> str:
    return event_id.partition("/")[0].removesuffix(".closed")


def unresolved_event(item: Event) -> bool:
    return item["event"] in {"request", "owed"} or (
        item["event"] == "close" and item.get("stage") == "unfinished"
    )


def scan_deadline(
    thread: str,
    request: Message,
    replies: list[Message],
    ack: Message | None,
    answers_to_questions: list[Message],
    events: list[Event],
    timers: dict[str, str],
) -> None:
    clock = now()
    if request.sent is None:
        return
    anchor = request
    if ack or answers_to_questions:
        anchor = max(
            [item for item in replies if item.kind in {"ack", "progress"} or item == ack]
            + answers_to_questions,
            key=lambda item: (item.sent or request.sent, message_name(item.name)[1], item.name),
        )
    anchor_time = anchor.sent or request.sent
    due = anchor.next_by or anchor_time + timedelta(minutes=30)
    stage = anchor.name
    timers[f"{thread}/{request.name}"] = utc(due)
    if not ack and not answers_to_questions and clock >= request.sent + timedelta(minutes=5):
        events.append(event("no-ack-5", thread, request.name, stage=stage))
    if clock >= due:
        reason = "response due" if ack or answers_to_questions else "ACK due"
        events.append(
            event("missed", thread, request.name, stage=stage, reason=reason, due=utc(due))
        )


def prune_temporary(
    folder: Path,
    cutoff: float,
    *,
    pattern: str = r"\.(?:macp-[a-z0-9_]{8}|.+\.[a-z0-9_]{8}\.tmp)",
) -> None:
    if not folder.is_dir() or folder.is_symlink():
        return
    for path in folder.iterdir():
        if not re.fullmatch(pattern, path.name):
            continue
        if path.lstat().st_mtime >= cutoff:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def address_argument(value: str) -> str:
    try:
        return checked_address(value)
    except Refused as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def canonical_argument(value: str) -> str:
    try:
        return session_ids.checked_address(value)
    except SessionIdError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def minutes_argument(value: str) -> float:
    try:
        minutes = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected minutes between 0 and 60") from error
    if not math.isfinite(minutes) or not 0 <= minutes <= 60:
        raise argparse.ArgumentTypeError("expected minutes between 0 and 60")
    return minutes


def pid_argument(value: str) -> int:
    try:
        pid = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a positive OS PID") from error
    if not 0 < pid <= 2**31 - 1:
        raise argparse.ArgumentTypeError("expected a positive OS PID")
    return pid


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, f"{self.prog}: {message}\n")


def parser() -> Parser:
    cli = Parser(description=__doc__)
    cli.add_argument(
        "--version", action="version", version=f"macp {__version__} (MACP {PROTOCOL_VERSION})"
    )
    commands = cli.add_subparsers(dest="command", required=True)

    def add(name: str, *, address: bool = True, token: bool = True, thread: bool = False) -> Parser:
        command = commands.add_parser(name)
        if thread:
            command.add_argument("thread")
        if address:
            command.add_argument(
                "--as",
                dest="address",
                type=address_argument if name == "register" else canonical_argument,
                required=True,
            )
        if token:
            command.add_argument("--token", required=name != "register")
        return command

    register = add("register")
    register.add_argument("--title")
    register.add_argument("--test-only", action="store_true")
    register.add_argument("--json", action="store_true")
    host = register.add_mutually_exclusive_group()
    host.add_argument("--host-session")
    host.add_argument("--detect-host", action="store_true")
    register.add_argument(
        "--kiro-session-start",
        action="store_true",
        help="read Kiro CLI V3 SessionStart JSON from stdin with --as kiro --detect-host",
    )
    add("unregister")
    sessions = add("sessions", address=False, token=False)
    sessions.add_argument("--json", action="store_true")
    threads = add("threads", address=False, token=False)
    threads.add_argument("--closed", action="store_true", help="also include closed threads")
    threads.add_argument("--json", action="store_true", help="show metadata with full routing IDs")
    opening = add("open")
    target = opening.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", type=address_argument)
    target.add_argument("--to-title")
    opening.add_argument("--to-agent", choices=AGENTS)
    opening.add_argument("--json", action="store_true")
    opening.add_argument("--topic", required=True)
    opening.add_argument("--body-file", required=True)
    send = add("send", thread=True)
    send.add_argument("--re", required=True)
    send.add_argument("--type", required=True, choices=sorted(OPENERS | {"answer", "progress"}))
    send.add_argument("--next-by")
    send.add_argument("--body-file", required=True)
    ack = add("ack", thread=True)
    ack.add_argument("--re", required=True)
    ack.add_argument("--text", required=True)
    add("claim", thread=True)
    release = add("release-claim", thread=True)
    release.add_argument("--expect", required=True)
    release.add_argument("--operator-confirmed", action="store_true")
    close = add("close", thread=True)
    close.add_argument("--body-file", required=True)
    close.add_argument("--operator-confirmed", action="store_true")
    add("clean")
    watch = add("watch")
    output = watch.add_mutually_exclusive_group()
    output.add_argument("--human", action="store_true", help="show readable titles and topics")
    output.add_argument("--json", action="store_true", help="emit JSON Lines (default)")
    watch_duration = watch.add_mutually_exclusive_group()
    watch_duration.add_argument("--minutes", default=60, type=minutes_argument)
    watch_duration.add_argument("--host-pid", type=pid_argument)
    watch.add_argument("--until-event", action="store_true")
    routing.add_commands(commands)
    orphans.add_commands(commands)
    return cli


def main() -> int:
    args = parser().parse_args()
    root = Path(os.environ.get("MACP_HOME", "~/.macp")).expanduser()
    try:
        if args.command not in {"routing", "thread", "threads"} and root.is_symlink():
            root = Path(os.path.realpath(root))
        macp = Macp(root)
        if args.command == "routing":
            return routing.run(macp, args)
        if args.command == "thread":
            return orphans.run(macp, args)
        if args.command in {"send", "ack", "claim", "release-claim", "close", "clean"}:
            macp.observe_actor(args.address, args.token)
        commands: dict[str, Callable[[], int | None]] = {
            "register": lambda: macp.register(args),
            "unregister": lambda: macp.unregister(args),
            "sessions": lambda: macp.sessions(args),
            "threads": lambda: macp.list_threads(args),
            "open": lambda: macp.open(args),
            "send": lambda: macp.send(args),
            "ack": lambda: macp.send(args),
            "claim": lambda: macp.claim(args),
            "release-claim": lambda: macp.release_claim(args),
            "close": lambda: macp.close(args),
            "clean": lambda: macp.clean(args),
            "watch": lambda: macp.watch(args),
        }
        return commands[args.command]() or 0
    except BrokenPipeError:
        # Discard buffered stdout so Python will not try to flush the broken pipe on exit.
        if sys.__stdout__ is not None and sys.stdout is sys.__stdout__:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        return 3 if args.command == "watch" and (args.host_pid or args.until_event) else 1
    except (
        Refused,
        StorageError,
        codex_session.SessionError,
        claude_session.SessionError,
        OSError,
        UnicodeError,
        ValueError,
    ) as error:
        print(f"macp: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
