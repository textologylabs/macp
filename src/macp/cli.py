"""Manage MACP messages, session registrations, and guarded switches."""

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
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

from macp import PROTOCOL_VERSION as PROTOCOL
from macp import __version__, switches
from macp.host import host_identity

AGENT = r"(?:claude|codex)"
SEAT = r"[A-Z0-9]{1,8}"
SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
ADDRESS = rf"{AGENT}(?:\.{SEAT}|:{SLUG})?"
STAMP = r"[0-9]{8}T[0-9]{6}Z"
OPENERS = {"request", "question"}
TYPES = OPENERS | {"ack", "progress", "answer", "close"}
WATCH_NOTICE = "Stopped watching messages. Type 'check messages' to resume."
POLL_SECONDS = 5.0
RETIRED_THREAD_SUFFIX = ".reserved.tmp"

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


def checked_address(value: str) -> str:
    if not re.fullmatch(ADDRESS, value):
        raise Refused("expected a valid MACP address")
    if ":" in value:
        checked_slug(value.split(":", 1)[1])
    return value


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


def read_regular(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise Refused(f"expected a regular file: {path.name}")
    return path.read_text(encoding="utf-8")


def write_atomic(path: Path, contents: str, *, exclusive: bool = False) -> None:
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

    @classmethod
    def read(cls, path: Path) -> Message:
        name_sender, _ = message_name(path.name)
        macp = "1.0"
        body = ""
        try:
            header, separator, body = read_regular(path).partition("\n\n")
            advertised = re.search(r"(?m)^MACP:[ \t]*([^\n]+)", header)
            if advertised:
                macp = advertised[1].strip()
            if version(macp) > version(PROTOCOL):
                return cls(path.name, name_sender, "", "", None, None, body, macp)
            fields = read_fields(header)
            sender = checked_address(fields.get("From", ""))
            recipient = checked_address(fields.get("To", ""))
            if sender != name_sender and (
                "__" in path.name or agent_of(sender) != agent_of(name_sender)
            ):
                raise Refused("message header and filename disagree about the sender")
            sent = read_utc(fields.get("Sent"))
        except FileNotFoundError:
            raise
        except (Refused, OSError, UnicodeError, ValueError) as error:
            return cls(path.name, name_sender, "", "", None, None, body, "1.0", issue=str(error))
        reference = fields.get("Re", "")
        kind = fields.get("Type")
        issue = None
        if not separator or not reference or fields.get("Complete") not in {"true", "false"}:
            issue = "missing message body separator, Re, or valid Complete field"
        elif kind is None and macp != "1.0":
            issue = "missing Type field"
        elif kind is not None and (kind not in TYPES or fields["Complete"] != completion(kind)):
            issue = "Type and Complete fields disagree"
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
    match = re.fullmatch(rf"{STAMP}__({ADDRESS})__([1-9][0-9]*)\.md", value)
    if not match:
        match = re.fullmatch(rf"{STAMP}-({ADDRESS})-([1-9][0-9]*)\.md", value)
    if not match:
        raise Refused("invalid MACP message name")
    return checked_address(match[1]), int(match[2])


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
        match = re.fullmatch(rf"{STAMP}__({ADDRESS})__({ADDRESS})__({SLUG})", base)
        legacy = match is None
        if legacy:
            # 1.0 addresses were bare agents or agent.SEAT. The topic can contain hyphens.
            old_address = rf"{AGENT}(?:\.{SEAT})?"
            match = re.fullmatch(rf"{STAMP}-({old_address})-to-({old_address})-({SLUG})", base)
        if not match:
            raise Refused("invalid MACP thread name")
        if not legacy:
            checked_slug(match[3])
        return cls(path, checked_address(match[1]), checked_address(match[2]), legacy, closed)

    def messages(self) -> list[Message]:
        messages = []
        with os.scandir(self.path) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.name.startswith(".") or not entry.name.endswith(".md"):
                    continue
                try:
                    message = Message.read(Path(entry.path))
                except (FileNotFoundError, Refused, UnicodeError):
                    # A malformed filename or unreadable header cannot identify a peer.
                    continue
                if self.includes_sender(message.sender):
                    messages.append(message)
        return messages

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
        if len(parts) == 3:
            try:
                return checked_address(parts[0]), parts[1], read_utc(parts[2])
            except Refused:
                pass
        if self.legacy:
            return claim, None, None
        raise Refused("thread has an invalid claim")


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
        self.state = root / "state"

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Keep registry comparisons and message mutations in one short transaction."""
        self.registry.mkdir(parents=True, exist_ok=True)
        directory = os.open(self.registry, os.O_RDONLY | os.O_DIRECTORY)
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

    def records(self) -> list[tuple[Path, Record]]:
        if not self.registry.is_dir():
            return []
        records = []
        for path in sorted(self.registry.iterdir()):
            if path.name.startswith("."):
                continue
            try:
                agent, name = path.name.split("-", 1)
                checked_slug(name)
                fields = read_fields(read_regular(path))
                if (
                    agent in {"claude", "codex"}
                    and fields.get("agent") == agent
                    and fields.get("name")
                ):
                    records.append((path, fields))
            except (FileNotFoundError, Refused, UnicodeError, ValueError):
                continue
        return records

    @staticmethod
    def named(record: Record) -> str:
        return record["agent"] + ":" + slug_title(record["name"])

    def record_path(self, address: str) -> Path:
        return self.registry / address.replace(":", "-", 1)

    def registry_entry(self, path: Path, *, allow_newer: bool = False) -> Record | None:
        if not path.exists() and not path.is_symlink():
            return None
        record = read_fields(read_regular(path))
        if not allow_newer and version(record.get("macp", "1.0")) > version(PROTOCOL):
            raise Refused("registry entry uses a newer MACP version")
        return record

    def current(self, address: str, token: str, *, refreshing: bool = False) -> Record:
        if ":" in address:
            record = self.registry_entry(self.record_path(address), allow_newer=True)
        else:
            record = next(
                (
                    entry
                    for _, entry in self.records()
                    if entry.get("token") == token and entry.get("agent") == agent_of(address)
                ),
                None,
            )
        if not record or record.get("token") != token:
            raise Displaced(f"displaced by a newer {address}, or registration missing")
        if version(record.get("macp", "1.0")) > version(PROTOCOL):
            raise Displaced(f"registration for {address} uses a newer MACP version")
        record_name = record.get("name", "")
        if record.get("agent") != agent_of(address) or not record_name:
            raise Refused("invalid registration")
        if ":" in address and address != self.named(record):
            raise Refused("registry filename and name disagree")
        if "." in address and record.get("seat") != address.split(".", 1)[1]:
            raise Refused("registration does not hold that seat address")
        if "." in address:
            self.check_seat_winner(record, refreshing=refreshing)
        return record

    def write_record(self, path: Path, record: Record) -> None:
        write_atomic(path, "".join(f"{key}: {value}\n" for key, value in record.items()))

    def register(self, args: argparse.Namespace) -> None:
        address = args.address
        agent = agent_of(address)
        started = now()
        if args.token and (args.project or args.seat or args.test_only):
            raise Refused("refresh changes only the title and last-scan")
        if not args.token and (not args.title or not args.project):
            raise Refused("registration requires --title and --project")

        with self.locked():
            if args.token:
                record = self.current(address, args.token)
                source = self.record_path(self.named(record))
                if args.title:
                    record["name"] = single_line(args.title, "title")
                destination = self.record_path(self.named(record))
                if destination != source and self.registry_entry(destination):
                    raise Refused("cannot rename a registration over an existing name")
                switches.record_agent_activity(self, self.named(record))
                record["last-scan"] = utc(now(), precise=True)
                self.write_record(destination, record)
                if destination != source:
                    try:
                        self.move_watch_cursor(source.name, destination.name, args.token)
                    except (OSError, Refused, UnicodeError):
                        destination.unlink()
                        raise
                    source.unlink()
                return

            title = single_line(args.title, "title")
            named = agent + ":" + slug_title(title)
            seat = args.seat or (address.split(".", 1)[1] if "." in address else "none")
            if ":" in address and address != named:
                raise Refused("address does not match the title slug")
            if "." in address and seat != address.split(".", 1)[1]:
                raise Refused("address and --seat disagree")
            path = self.record_path(named)
            existing = self.registry_entry(path)
            if existing and read_utc(existing.get("started")) >= started:
                raise Displaced(f"displaced by a newer {named}")
            switches.record_agent_activity(self, named)
            token = secrets.token_hex(16)
            self.write_record(
                path,
                {
                    "agent": agent,
                    "name": title,
                    "macp": PROTOCOL,
                    "seat": seat,
                    "project": single_line(args.project, "project"),
                    "started": utc(started, precise=True),
                    "last-scan": utc(now(), precise=True),
                    "token": token,
                    "test-only": "true" if args.test_only else "false",
                },
            )
        print(token)

    def move_watch_cursor(self, source: str, destination: str, token: str) -> None:
        path = self.state / (source + ".json")
        cursor = WatchCursor.read(path)
        if cursor is not None and cursor.generation == hashlib.sha256(token.encode()).hexdigest():
            path.replace(self.state / (destination + ".json"))

    def sessions(self) -> None:
        print("No.\tAgent\tName\tSeat\tProject\tLast scan (UTC)\tStatus")
        for index, (_, entry) in enumerate(self.records(), 1):
            scan = entry.get("last-scan", "")
            status = []
            try:
                status.append(
                    "inactive" if now() - read_utc(scan) > timedelta(hours=1) else "active"
                )
            except Refused:
                status.append("unknown")
            if entry.get("test-only") == "true":
                status.append("test-only")
            peer_version = entry.get("macp", "1.0")
            if peer_version != PROTOCOL:
                status.append(f"MACP {peer_version}")
            fields = [entry.get(key, "") for key in ("agent", "name", "seat", "project")]
            print("\t".join([str(index), *fields, scan, ", ".join(status)]))

    def seat_entries(self, agent: str, seat: str) -> list[Record]:
        return [
            entry
            for _, entry in self.records()
            if entry.get("agent") == agent and entry.get("seat") == seat
        ]

    def seat_winner(self, agent: str, seat: str) -> Record | None:
        cutoff = now() - timedelta(hours=1)
        candidates = []
        for entry in self.seat_entries(agent, seat):
            try:
                if (
                    entry.get("test-only") != "true"
                    and version(entry.get("macp", "1.0")) <= version(PROTOCOL)
                    and read_utc(entry.get("last-scan")) >= cutoff
                ):
                    candidates.append((read_utc(entry.get("started")), entry))
            except Refused:
                continue
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        if candidates and (len(candidates) == 1 or candidates[0][0] != candidates[1][0]):
            return candidates[0][1]
        return None

    def check_seat_winner(self, record: Record, *, refreshing: bool = False) -> None:
        seat = record.get("seat", "none")
        if seat == "none" or record.get("test-only") == "true":
            return
        winner = self.seat_winner(record["agent"], seat)
        if winner and winner.get("token") != record["token"]:
            if refreshing and read_utc(record.get("started")) > read_utc(winner.get("started")):
                return
            raise Displaced(f"displaced from seat {seat} by a newer registration", "seat")

    def matches(self, address: str, record: Record, *, allow_legacy_bare: bool = False) -> bool:
        if address == self.named(record):
            return True
        agent = record["agent"]
        if "." in address and agent_of(address) == agent:
            seat = address.split(".", 1)[1]
            winner = self.seat_winner(agent, seat)
            return bool(winner and winner.get("token") == record["token"])
        if allow_legacy_bare and address == agent:
            entries = [
                item
                for _, item in self.records()
                if item.get("agent") == agent and item.get("test-only") != "true"
            ]
            return len(entries) == 1 and entries[0].get("token") == record["token"]
        return False

    def thread(self, name: str, *, closed: bool = False) -> Thread:
        if "/" in name or "\\" in name:
            raise Refused("invalid MACP thread name")
        thread = Thread.at(self.inbox / name)
        if thread.closed != closed or thread.path.is_symlink() or not thread.path.is_dir():
            raise Refused("thread is closed or missing")
        return thread

    def threads(self) -> Iterator[Thread]:
        if not self.inbox.is_dir():
            return
        for path in sorted(self.inbox.iterdir()):
            if path.is_symlink() or not path.is_dir():
                continue
            try:
                yield Thread.at(path)
            except Refused:
                continue

    def role(self, thread: Thread, messages: list[Message], record: Record) -> str | None:
        if self.matches(thread.initiator(messages), record, allow_legacy_bare=thread.legacy):
            return "initiator"
        if self.matches(thread.target, record):
            return "recipient"
        if thread.target == record["agent"]:
            claim = thread.claim()
            if claim is None:
                return "unclaimed" if record.get("test-only") != "true" else None
            if claim[1] == record["token"]:
                return "recipient"
            if thread.legacy and claim[1] is None:
                labels = {self.named(record), f"{record['agent']} ({record['name']})"}
                if "." in claim[0] and self.matches(claim[0], record):
                    labels.add(claim[0])
                if claim[0] in labels:
                    return "recipient"
        return None

    def envelope_address(self, address: str, record: Record) -> str:
        if "." in address:
            if not self.matches(address, record):
                raise Refused("seat address does not identify one current session")
            return address
        return self.named(record)

    def participant_address(
        self, thread: Thread, address: str, record: Record, role: str, initiator: str
    ) -> str:
        participant = initiator if role == "initiator" else thread.target
        if participant not in {"claude", "codex"}:
            return participant
        if role == "recipient":
            claim = thread.claim()
            if claim and claim[1] is not None:
                return claim[0]
        return self.envelope_address(address, record)

    def body(self, args: argparse.Namespace) -> str:
        return Path(args.body_file).read_text(encoding="utf-8").rstrip("\n")

    def format_message(
        self,
        moment: datetime,
        sender: str,
        recipient: str,
        reference: str,
        kind: str,
        body: str,
        next_by: datetime | None = None,
    ) -> str:
        fields = [
            ("From", sender),
            ("To", recipient),
            ("Re", reference),
            ("MACP", PROTOCOL),
            ("Type", kind),
            ("Complete", completion(kind)),
            ("Sent", utc(moment)),
        ]
        if next_by:
            fields.append(("Next-by", utc(next_by)))
        return "".join(f"{key}: {value}\n" for key, value in fields) + "\n" + body + "\n"

    def open(self, args: argparse.Namespace) -> None:
        target = checked_address(args.to)
        topic = checked_slug(args.topic)
        body = self.body(args)
        while True:
            with self.locked():
                record = self.current(args.address, args.token)
                sender = self.envelope_address(args.address, record)
                if self.matches(target, record):
                    raise Refused("a session cannot open a thread to itself")
                moment = now()
                stamp = moment.strftime("%Y%m%dT%H%M%SZ")
                name = f"{stamp}__{sender}__{target}__{topic}"
                self.inbox.mkdir(parents=True, exist_ok=True)
                destination = self.inbox / name
                collision = any(
                    os.path.lexists(path)
                    for path in (
                        destination,
                        self.inbox / (name + ".closed"),
                        self.inbox / f".{name}{RETIRED_THREAD_SUFFIX}",
                    )
                )
                if not collision:
                    switches.record_agent_activity(self, self.named(record))
                    with tempfile.TemporaryDirectory(prefix=".macp-", dir=self.inbox) as staging:
                        path = Path(staging) / "thread"
                        path.mkdir()
                        message = f"{stamp}__{sender}__1.md"
                        write_atomic(
                            path / message,
                            self.format_message(moment, sender, target, "—", "request", body),
                        )
                        path.rename(destination)
                    print(name)
                    return
            time.sleep(1 - moment.microsecond / 1_000_000)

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
                            moment, sender, recipient, reference, kind, body, next_by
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
            messages = thread.messages()
            role = self.role(thread, messages, record)
            if role not in {"initiator", "recipient"}:
                raise Refused("only a current thread participant may publish")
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
            sender = self.participant_address(thread, args.address, record, role, initiator)
            claim = thread.claim() if thread.target in {"claude", "codex"} else None
            recipient = initiator if role == "recipient" else thread.target
            if role == "initiator" and claim and claim[1] is not None:
                recipient = claim[0]
            switches.record_agent_activity(self, self.named(record))
            print(self.publish(thread, messages, sender, recipient, args.re, kind, body, next_by))

    def claim(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            thread = self.thread(args.thread)
            messages = thread.messages()
            if (
                record.get("test-only") == "true"
                or thread.target != record["agent"]
                or self.role(thread, messages, record) == "initiator"
            ):
                raise Refused("only an eligible session of the addressed agent may claim")
            if closing_message(thread, messages):
                raise Refused("thread is closing")
            claim = thread.claim()
            if claim:
                if claim[1] == args.token:
                    return
                raise Refused("thread is already claimed")
            sender = self.envelope_address(args.address, record)
            switches.record_agent_activity(self, self.named(record))
            write_atomic(
                thread.path / "claimed-by", f"{sender} {args.token} {utc(now())}\n", exclusive=True
            )

    def release_claim(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            thread = self.thread(args.thread)
            messages = thread.messages()
            if not args.operator_confirmed or self.role(thread, messages, record) != "initiator":
                raise Refused(
                    "only the initiator may release a claim with the operator's confirmation"
                )
            if closing_message(thread, messages):
                raise Refused("thread is closing")
            claim = thread.claim()
            if not claim:
                return
            if (claim[1] or claim[0]) != args.expect:
                raise Refused("current claim does not match --expect")
            switches.record_agent_activity(self, self.named(record))
            (thread.path / "claimed-by").unlink()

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
                if self.role(closed, closed.messages(), record) != "initiator":
                    raise Refused("only the initiator may close the thread")
                return
            thread = self.thread(args.thread)
            messages = thread.messages()
            if self.role(thread, messages, record) != "initiator":
                raise Refused("only the initiator may close the thread")
            closing = closing_message(thread, messages)
            if closing is None:
                sender = self.participant_address(
                    thread, args.address, record, "initiator", thread.initiator(messages)
                )
                opening = next((item for item in messages if item.reference in {"—", "-"}), None)
                if opening is None:
                    raise Refused("thread is missing its opening message")
                switches.record_agent_activity(self, self.named(record))
                self.publish(thread, messages, sender, thread.target, opening.name, "close", body)
            else:
                switches.record_agent_activity(self, self.named(record))
            thread.path.rename(self.inbox / closed_name)

    def clean(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            switches.record_agent_activity(self, self.named(record))
            moment = now()
            errors = []
            removed_threads: set[str] = set()
            cutoff = moment.timestamp() - timedelta(hours=24).total_seconds()
            for folder in (self.inbox, self.registry, self.state):
                try:
                    prune_temporary(folder, cutoff)
                except OSError as error:
                    errors.append(f"{folder.name}: {error.strerror}")
            for thread in self.threads():
                try:
                    prune_temporary(thread.path, cutoff)
                    messages = thread.messages()
                    role = self.role(thread, messages, record)
                    close = closing_message(thread, messages)
                    if not close or close.sent is None:
                        continue
                    if not thread.closed and role == "initiator":
                        if os.path.lexists(thread.path.with_name(thread.path.name + ".closed")):
                            raise Refused("closed destination already exists")
                        thread.path.rename(thread.path.with_name(thread.path.name + ".closed"))
                    elif thread.closed and (
                        role == "recipient"
                        or (role == "initiator" and moment >= close.sent + timedelta(hours=1))
                    ):
                        name = thread.path.name.removesuffix(".closed")
                        if not thread.legacy and name.partition("__")[0] >= moment.strftime(
                            "%Y%m%dT%H%M%SZ"
                        ):
                            # Keep a cleaned name from being reallocated in the same second.
                            reservation = self.inbox / f".{name}{RETIRED_THREAD_SUFFIX}"
                            if not os.path.lexists(reservation):
                                write_atomic(reservation, "", exclusive=True)
                        with tempfile.TemporaryDirectory(
                            prefix=".macp-", dir=self.inbox
                        ) as staging:
                            thread.path.rename(Path(staging) / "thread")
                        removed_threads.add(name)
                except (OSError, Refused, UnicodeError) as error:
                    errors.append(f"{thread.path.name}: {error}")
            for path, entry in self.records():
                try:
                    supported = version(entry.get("macp", "1.0")) <= version(PROTOCOL)
                    stale = moment - read_utc(entry.get("last-scan")) > timedelta(hours=24)
                    if supported and stale and entry.get("token") != args.token:
                        (self.state / (path.name + ".json")).unlink(missing_ok=True)
                        path.unlink(missing_ok=True)
                except (OSError, Refused) as error:
                    errors.append(f"{path.name}: {error}")
            for path in self.state.glob("*.json"):
                try:
                    if not re.fullmatch(rf"{AGENT}-{SLUG}", path.stem):
                        continue
                    if not (self.registry / path.stem).exists() and path.lstat().st_mtime < cutoff:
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
            record = self.current(args.address, args.token, refreshing=True)
            self.check_seat_winner(record, refreshing=True)
            registry_path = self.record_path(self.named(record))
            scanned_at = utc(now(), precise=True)
            record["last-scan"] = scanned_at
            self.write_record(registry_path, record)
            events: list[Event] = []
            timers: dict[str, str] = {}
            for path, entry in self.records():
                peer = entry.get("macp", "1.0")
                try:
                    if version(peer) > version(PROTOCOL):
                        events.append(
                            event("version", message=path.name, actual=peer, source="registry")
                        )
                except Refused:
                    continue
            for thread in self.threads():
                try:
                    messages = thread.messages()
                    role = self.role(thread, messages, record)
                except (OSError, Refused, UnicodeError) as error:
                    events.append(event("error", thread.path.name, reason=str(error)))
                    continue
                if role:
                    self.scan_thread(thread, messages, role, events, timers)
                if "." in thread.target and (
                    role == "initiator"
                    or (
                        record["agent"] == agent_of(thread.target)
                        and record.get("seat") == thread.target.split(".", 1)[1]
                    )
                ):
                    agent, seat = thread.target.split(".", 1)
                    if self.seat_winner(agent, seat) is None:
                        events.append(event("seat-conflict", thread.path.name, seat=thread.target))
            if self.state.exists() and not self.state.is_dir():
                raise Refused("watch state path is not a directory")
            state_path = self.state / (registry_path.name + ".json")
            cursor = WatchCursor.read(state_path)
            if cursor is not None and cursor.generation != generation:
                cursor = None
            return WatchPoll(registry_path.name, scanned_at, events, timers, cursor)

    def save_watch_poll(
        self, args: argparse.Namespace, generation: str, poll: WatchPoll, delivered: set[str]
    ) -> None:
        with self.locked():
            try:
                record = self.current(args.address, args.token, refreshing=True)
            except Displaced as error:
                if error.reason != "name" or ":" not in args.address:
                    raise
                renamed = [
                    entry
                    for _, entry in self.records()
                    if entry.get("token") == args.token and entry["agent"] == agent_of(args.address)
                ]
                if len(renamed) != 1:
                    raise
                # A title refresh can rename a registration while its stdout is flushing.
                record = self.current(self.named(renamed[0]), args.token, refreshing=True)
            self.check_seat_winner(record, refreshing=True)
            self.state.mkdir(parents=True, exist_ok=True)
            registration = self.record_path(self.named(record)).name
            path = self.state / (registration + ".json")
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
        self.state.mkdir(parents=True, exist_ok=True)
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
        registered = {
            hashlib.sha256(token.encode()).hexdigest()
            for _, record in self.records()
            if (token := record.get("token"))
        }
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
                if version(item.macp) > version(PROTOCOL):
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
            if version(item.macp) > version(PROTOCOL):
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
                and version(reply.macp) <= version(PROTOCOL)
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

    def watch_poll(self, args: argparse.Namespace, generation: str, first: bool) -> bool | None:
        with self.locked():
            # Validate before allocating state for a generation, including a contended poll.
            record = self.current(args.address, args.token, refreshing=True)
            self.check_seat_winner(record, refreshing=True)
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
                print(json.dumps(item), flush=True)
                emitted.add(event_id)
            if fresh or poll.cursor is None or poll.cursor.timers != poll.timers:
                # The registry lock is free while stdout may block. Only flushed IDs reach disk.
                self.save_watch_poll(args, generation, poll, fresh)
            return bool(fresh)

    def watch(self, args: argparse.Namespace) -> int:
        host_pid: int | None = args.host_pid
        minutes: float = args.minutes
        opt_in = host_pid is not None or args.until_event
        end = None if host_pid is not None else time.monotonic() + minutes * 60
        generation = hashlib.sha256(args.token.encode()).hexdigest()
        host_started: tuple[int, ...] | None = None
        first_poll = True
        while True:
            try:
                if host_pid is not None:
                    current = host_identity(host_pid)
                    if current is None or (host_started is not None and current != host_started):
                        print(json.dumps(event("host-exited", pid=host_pid)), flush=True)
                        return 4
                    host_started = current
                fresh = self.watch_poll(args, generation, first_poll)
                if fresh is not None:
                    first_poll = False
            except BrokenPipeError:
                raise
            except Displaced as error:
                print(
                    json.dumps(
                        event(
                            "displaced",
                            message=args.address,
                            reason=error.reason,
                            detail=str(error),
                        )
                    ),
                    flush=True,
                )
                return 1
            except (OSError, Refused, UnicodeError, ValueError) as error:
                print(
                    json.dumps(event("error", message=args.address, reason=str(error))), flush=True
                )
                return 3 if opt_in else 1
            if args.until_event and fresh:
                return 0
            remaining = None if end is None else end - time.monotonic()
            if remaining is not None and remaining <= 0:
                print(json.dumps(event("timeout", notice=WATCH_NOTICE)), flush=True)
                return 124 if opt_in else 0
            time.sleep(POLL_SECONDS if remaining is None else min(POLL_SECONDS, remaining))

    def who(self, args: argparse.Namespace) -> None:
        unclear = "Unclear: the seat file is missing or unreadable. Nobody is driving until you resolve it."
        try:
            line = read_regular(self.root / "seat").strip()
            phase, number, coordinator, since = parse_seat(line)
            roster = self.roster()
            if coordinator and coordinator not in roster:
                raise Refused("coordinator is absent from the roster")
        except (OSError, Refused, UnicodeError):
            print(unclear)
            return

        seat = self.address_seat(args.address)
        second: str | None
        if phase.startswith("owner: "):
            owner = phase.removeprefix("owner: ")
            first = f"Driving: {owner} (switch {number}, since {since})."
            if args.address and agent_of(args.address) != owner:
                second = "This session is the other agent's: read-only."
            else:
                second = self.seat_status(args.address, seat, roster)
                if second is None:
                    handover = self.root / "handover" / f"{seat}.md"
                    if handover.is_file():
                        second = f"This session ({seat}) must receive its handover first."
                    else:
                        second = f"This session ({seat}) drives."
        else:
            state, direction = phase.split(": ", 1)
            old, incoming = direction.split(" -> ")
            if state == "releasing":
                pending = [item for item in roster if not self.released(item, number, direction)]
                first = (
                    f"Switch {number} under way: releasing {direction}, coordinator {coordinator}."
                )
                first += f" Still to release: {', '.join(pending) if pending else 'none'}."
            else:
                first = f"Switch {number} ready: {direction}. Nobody is driving until {incoming} takes over."

            second = self.seat_status(args.address, seat, roster)
            if second is None:
                agent = agent_of(args.address)
                if state == "releasing" and agent == old:
                    if seat == coordinator:
                        second = f"This session ({seat}) may only coordinate the recorded release."
                    else:
                        second = f"This session ({seat}) may only finish the release: write its handover file, then go read-only."
                elif state == "ready" and agent == incoming:
                    second = f"This {incoming.capitalize()} session may take over, on the operator's instruction."
                else:
                    second = f"This session ({seat}) is read-only."
        print(first, second)

    def roster(self) -> list[str]:
        lines = read_regular(self.root / "roster").splitlines()
        roster = []
        for line in lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            seat, separator, _ = line.partition("|")
            seat = seat.strip()
            if not separator or not re.fullmatch(SEAT, seat) or seat in roster:
                raise Refused("invalid MACP roster")
            roster.append(seat)
        return roster

    def address_seat(self, address: str | None) -> str | None:
        if not address:
            return None
        if "." in address:
            return address.split(".", 1)[1]
        if ":" in address:
            try:
                record = self.registry_entry(self.record_path(address))
                return record.get("seat") if record else None
            except (Refused, UnicodeError, OSError):
                return None
        return None

    def seat_status(self, address: str | None, seat: str | None, roster: list[str]) -> str | None:
        if not address or seat not in roster:
            return "This session is unlisted: read-only."
        registrations = self.seat_entries(agent_of(address), seat)
        if (
            len(registrations) != 1
            or registrations[0].get("test-only") == "true"
            or not self.matches(address, registrations[0])
        ):
            return f"This session ({seat}) has no verified working registration: read-only."
        return None

    def released(self, seat: str, number: int, direction: str) -> bool:
        try:
            header = read_regular(self.root / "handover" / f"{seat}.md").splitlines()[0]
        except (OSError, Refused, UnicodeError, IndexError):
            return False
        expected = f"switch: {number} · seat: {seat} · {direction} · status: "
        if header == expected + "released":
            return True
        return bool(
            re.fullmatch(re.escape(expected) + r"no live session, confirmed by .+ at [^ ]+", header)
        )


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


def prune_temporary(folder: Path, cutoff: float) -> None:
    if not folder.is_dir() or folder.is_symlink():
        return
    for path in folder.iterdir():
        if not re.fullmatch(r"\.(?:macp-[a-z0-9_]{8}|.+\.[a-z0-9_]{8}\.tmp)", path.name):
            continue
        if path.lstat().st_mtime >= cutoff:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def parse_seat(line: str) -> tuple[str, int, str | None, str]:
    ownership = rf"((?:owner: {AGENT})|(?:(?:releasing|ready): {AGENT} -> {AGENT}))"
    match = re.fullmatch(
        rf"{ownership} · switch ([0-9]+)(?: · coordinator ({SEAT}))? · since (\S+)", line
    )
    if not match:
        raise Refused("invalid MACP seat")
    phase, number, coordinator, since = match.groups()
    read_utc(since)
    if " -> " in phase:
        old, incoming = phase.split(": ", 1)[1].split(" -> ")
        if old == incoming or (phase.startswith("releasing:") != (coordinator is not None)):
            raise Refused("invalid MACP switch direction or coordinator")
    return phase, int(number), coordinator, since


def seat_argument(value: str) -> str:
    if not re.fullmatch(SEAT, value):
        raise argparse.ArgumentTypeError("expected a roster seat")
    return value


def address_argument(value: str) -> str:
    try:
        return checked_address(value)
    except Refused as error:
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
    cli.add_argument("--version", action="version", version=f"macp {__version__} (MACP {PROTOCOL})")
    commands = cli.add_subparsers(dest="command", required=True)

    def add(name: str, *, address: bool = True, token: bool = True, thread: bool = False) -> Parser:
        command = commands.add_parser(name)
        if thread:
            command.add_argument("thread")
        if address:
            command.add_argument(
                "--as", dest="address", type=address_argument, required=name != "who"
            )
        if token:
            command.add_argument("--token", required=name != "register")
        return command

    add("who", token=False)
    register = add("register")
    register.add_argument("--title")
    register.add_argument("--seat", type=seat_argument)
    register.add_argument("--project")
    register.add_argument("--test-only", action="store_true")
    add("sessions", address=False, token=False)
    opening = add("open")
    opening.add_argument("--to", required=True)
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
    add("clean")
    watch = add("watch")
    watch_duration = watch.add_mutually_exclusive_group()
    watch_duration.add_argument("--minutes", default=60, type=minutes_argument)
    watch_duration.add_argument("--host-pid", type=pid_argument)
    watch.add_argument("--until-event", action="store_true")
    switches.add_commands(commands)
    return cli


def main() -> int:
    args = parser().parse_args()
    root = Path(os.environ.get("MACP_HOME", "~/.macp")).expanduser()
    try:
        if args.command not in {"who", "seat", "handover", "switch"} and root.is_symlink():
            root = Path(os.path.realpath(root))
        macp = Macp(root)
        if args.command == "who":
            with switches.shared_lock(macp):
                diagnostic = switches.who_diagnostic(macp)
                if diagnostic:
                    print(diagnostic)
                else:
                    macp.who(args)
            return 0
        if args.command in {"seat", "handover", "switch"}:
            return switches.run(macp, args)
        commands: dict[str, Callable[[], int | None]] = {
            "register": lambda: macp.register(args),
            "sessions": macp.sessions,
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
    except (Refused, switches.SwitchError, OSError, UnicodeError, ValueError) as error:
        print(f"macp: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
