"""Manage MACP messages, session registrations, and repository ownership."""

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
from macp import __version__, codex_session, projects
from macp.host import host_identity
from macp.project_store import KEY as PROJECT_KEY
from macp.project_store import ProjectError

AGENT = r"(?:claude|codex)"
LEGACY_SEAT = r"[A-Z0-9]{1,8}"
SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
ADDRESS = rf"{AGENT}(?::{SLUG})?"
STORED_ADDRESS = rf"{AGENT}(?:\.{LEGACY_SEAT}|:{SLUG})?"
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


def checked_address(value: str, *, stored: bool = False) -> str:
    if not stored and re.fullmatch(rf"{AGENT}\.{LEGACY_SEAT}", value):
        raise Refused("seat addresses are retired; use a named session or bare agent")
    if not re.fullmatch(STORED_ADDRESS if stored else ADDRESS, value):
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
    project: str | None = None

    @classmethod
    def read(cls, path: Path) -> Message:
        name_sender, _ = message_name(path.name)
        macp = "1.0"
        body = ""
        project = None
        try:
            header, separator, body = read_regular(path).partition("\n\n")
            advertised = re.search(r"(?m)^MACP:[ \t]*([^\n]+)", header)
            if advertised:
                macp = advertised[1].strip()
            project_field = re.search(r"(?m)^Project:[ \t]*([^\n]*)", header)
            if project_field:
                project = project_field[1].strip()
            advertised_version = version(macp)
            if advertised_version < (2,):
                project = None
            if advertised_version > version(PROTOCOL):
                return cls(path.name, name_sender, "", "", None, None, body, macp, project=project)
            fields = read_fields(header)
            sender = checked_address(fields.get("From", ""), stored=True)
            recipient = checked_address(fields.get("To", ""), stored=True)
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
                "1.0",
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
        match = re.fullmatch(rf"{STAMP}-({STORED_ADDRESS})-([1-9][0-9]*)\.md", value)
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
            old_address = rf"{AGENT}(?:\.{LEGACY_SEAT})?"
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
            and (opening.issue or version(opening.macp) > version(PROTOCOL))
        ):
            raise Refused("invalid repository association on the opening message")
        if any(item.project is not None and item.project != key for item in messages):
            raise Refused("message Project key differs from the opening message")
        return key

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
                return checked_address(parts[0], stored=True), parts[1], read_utc(parts[2])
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

    def record_file(self, record: Record) -> Path:
        storage = record.get("storage", self.named(record))
        if ":" not in checked_address(storage) or agent_of(storage) != record["agent"]:
            raise Refused("invalid registry storage address")
        return self.record_path(storage)

    @staticmethod
    def registration_live(record: Record, moment: datetime | None = None) -> bool:
        if "host-ended" in record:
            return False
        try:
            return (moment or now()) - read_utc(record.get("last-scan")) <= timedelta(hours=1)
        except Refused:
            return False

    def aliases(self, record: Record) -> list[str]:
        if "aliases" not in record:
            return []
        try:
            aliases = json.loads(record["aliases"])
            if (
                isinstance(aliases, list)
                and all(
                    isinstance(alias, str)
                    and ":" in checked_address(alias)
                    and agent_of(alias) == record["agent"]
                    and alias != self.named(record)
                    for alias in aliases
                )
                and len(set(aliases)) == len(aliases)
            ):
                return list(aliases)
        except (ValueError, Refused):
            pass
        raise Refused("invalid registration aliases")

    @staticmethod
    def alias_evidence_names(raw: str, address: str) -> bool:
        # A damaged list can still reserve a route through an intact address token.
        if re.search(rf"(?<![a-z0-9:-]){re.escape(address)}(?![a-z0-9:-])", raw):
            return True
        for field in re.finditer(r'"(?:[^"\\]|\\.)*"', raw):
            try:
                if json.loads(field[0]) == address:
                    return True
            except ValueError:
                continue
        return False

    def registry_entry(self, path: Path, *, allow_newer: bool = False) -> Record | None:
        if not path.exists() and not path.is_symlink():
            return None
        record = read_fields(read_regular(path))
        if not allow_newer and version(record.get("macp", "1.0")) > version(PROTOCOL):
            raise Refused("registry entry uses a newer MACP version")
        return record

    def find_registration(
        self, address: str, *, allow_newer: bool = False
    ) -> tuple[Path, Record] | None:
        if ":" not in checked_address(address):
            raise Refused("registration lookup requires a named address")
        direct = self.record_path(address)
        ordinary = self.registry_entry(direct, allow_newer=True)
        rows = [(path, row) for path, row in self.records() if path != direct]
        if ordinary is not None:
            if ordinary.get("agent") != agent_of(address) or self.record_file(ordinary) != direct:
                raise Refused("registry filename and storage address disagree")
            rows.insert(0, (direct, ordinary))
        candidates = []
        for path, row in rows:
            if row.get("agent") != agent_of(address):
                continue
            try:
                primary = self.named(row)
            except Refused:
                continue
            aliases: list[str] = []
            if self.registration_live(row):
                try:
                    aliases = self.aliases(row)
                except Refused:
                    if (
                        path == direct
                        or primary == address
                        or self.alias_evidence_names(row["aliases"], address)
                    ):
                        raise
            if primary == address or address in aliases:
                if self.record_file(row) != path:
                    raise Refused("registry filename and storage address disagree")
                candidates.append((path, row))
        if not candidates:
            return None
        live = [item for item in candidates if self.registration_live(item[1])]
        if len(live) > 1:
            raise Refused("registration name or alias is ambiguous")
        found = live[0] if live else max(candidates, key=lambda item: item[1].get("last-scan", ""))
        if not allow_newer and version(found[1].get("macp", "1.0")) > version(PROTOCOL):
            raise Refused("registry entry uses a newer MACP version")
        return found

    def current(self, address: str, token: str, *, allow_ended: bool = False) -> Record:
        checked_address(address)
        if ":" in address:
            match = self.find_registration(address, allow_newer=True)
            record = match[1] if match else None
        else:
            record = next(
                (
                    entry
                    for _, entry in self.records()
                    if entry.get("token") == token and entry.get("agent") == agent_of(address)
                ),
                None,
            )
            if record is not None:
                match = self.find_registration(self.named(record), allow_newer=True)
                if match is None or match[1].get("token") != token:
                    record = None
        if not record or record.get("token") != token:
            raise Displaced(f"displaced by a newer {address}, or registration missing")
        if version(record.get("macp", "1.0")) > version(PROTOCOL):
            raise Displaced(f"registration for {address} uses a newer MACP version")
        record_name = record.get("name", "")
        if record.get("agent") != agent_of(address) or not record_name:
            raise Refused("invalid registration")
        if not allow_ended and "host-ended" in record:
            raise Displaced(f"host ended for {address}; register a new generation", "host")
        return record

    def current_watch_record(
        self, address: str, token: str, *, allow_ended: bool = False
    ) -> Record:
        try:
            return self.current(address, token, allow_ended=allow_ended)
        except Displaced as error:
            if error.reason != "name" or ":" not in address:
                raise
            renamed = [
                entry
                for _, entry in self.records()
                if entry.get("token") == token and entry["agent"] == agent_of(address)
            ]
            if len(renamed) != 1:
                raise
            return self.current(self.named(renamed[0]), token, allow_ended=allow_ended)

    def write_record(self, path: Path, record: Record) -> None:
        write_atomic(path, "".join(f"{key}: {value}\n" for key, value in record.items()))

    @staticmethod
    def refresh_liveness(record: Record, moment: datetime | None = None) -> None:
        moment = moment or now()
        epoch = record.get("liveness", "1")
        if not re.fullmatch(r"[1-9][0-9]*", epoch):
            raise Refused("invalid registration liveness")
        started = read_utc(record.get("started"))
        last_scan = read_utc(record.get("last-scan"))
        if last_scan < started or moment - last_scan > timedelta(hours=1):
            epoch = str(int(epoch) + 1)
            record.pop("aliases", None)
        record["liveness"] = epoch
        record["last-scan"] = utc(max(moment, started, last_scan), precise=True)

    def host_registration(
        self, agent: str, host: str, moment: datetime
    ) -> tuple[Path, Record] | None:
        entries = [
            (path, row)
            for path, row in self.records()
            if row.get("agent") == agent and row.get("host-session") == host
        ]
        live = [item for item in entries if self.registration_live(item[1], moment)]
        if len(live) > 1:
            raise Refused("multiple live registrations have the same host session")
        if not entries:
            return None
        found = live[0] if live else max(entries, key=lambda item: item[1].get("last-scan", ""))
        if self.record_file(found[1]) != found[0]:
            raise Refused("registry filename and storage address disagree")
        if version(found[1].get("macp", "1.0")) > version(PROTOCOL):
            raise Refused("registry entry uses a newer MACP version")
        return found

    def registration_slot(self, named: str) -> str:
        if not os.path.lexists(self.record_path(named)):
            return named
        agent = agent_of(named)
        while True:
            slot = f"{agent}:host-{secrets.token_hex(12)}"
            if not os.path.lexists(self.record_path(slot)):
                return slot

    def refresh_registration(
        self, record: Record, title: str | None, moment: datetime, *, host_metadata: bool = False
    ) -> str:
        source = self.record_file(record)
        previous = self.named(record)
        live = self.registration_live(record, moment)
        title_changed = title is not None and title != record["name"]
        aliases = self.aliases(record) if live else []
        self.refresh_liveness(record, moment)
        if title is not None:
            record["name"] = single_line(title, "title")
        named = self.named(record)
        destination = source
        if named != previous:
            occupied = self.find_registration(named)
            hosted = "host-session" in record
            if (
                occupied is not None
                and occupied[0] != source
                and (not hosted or self.registration_live(occupied[1], moment))
            ):
                raise Refused("cannot rename a registration over an existing name or live alias")
            if hosted:
                record.setdefault("storage", previous)
                if live:
                    aliases.append(previous)
                retained = sorted(set(aliases) - {named})
                if retained:
                    record["aliases"] = json.dumps(retained)
                else:
                    record.pop("aliases", None)
            else:
                slot = self.registration_slot(named)
                destination = self.record_path(slot)
                if slot == named:
                    record.pop("storage", None)
                else:
                    record["storage"] = slot

        scope = record.get("project")
        metadata = host_metadata or ("host-session" in record and title_changed)
        if not metadata and scope is not None and record.get("macp") == PROTOCOL:
            if not re.fullmatch(PROJECT_KEY, scope):
                raise Refused("invalid registered repository scope")
            projects.record_activity(self, record, scope)
        self.write_record(destination, record)
        if destination != source:
            try:
                self.move_watch_cursor(source.name, destination.name, record["token"])
            except (OSError, Refused, UnicodeError):
                destination.unlink()
                raise
            source.unlink()
        return named

    def register(self, args: argparse.Namespace) -> None:
        address = args.address
        agent = agent_of(address)
        started = now()
        title: str | None = args.title
        host: str | None = args.host_session
        if args.token and (args.project or args.test_only or args.detect_host or host is not None):
            raise Refused("refresh changes only the title and last-scan")
        if args.detect_host:
            if address != "codex":
                raise Refused("--detect-host requires --as codex")
            title, host = codex_session.detect(title)
        if host is not None and single_line(host, "host session").strip() != host:
            raise Refused("host session must not have surrounding whitespace")
        if not args.token and not title:
            raise Refused("registration requires --title")
        project = None
        if not args.token:
            directory = Path(args.project).expanduser() if args.project else Path.cwd()
            project = projects.resolve_project(directory)

        with self.locked():
            moment = now()
            if args.token:
                record = self.current(address, args.token)
                named = self.refresh_registration(record, title, moment)
                token = record["token"]
            else:
                assert title is not None
                title = single_line(title, "title")
                named = agent + ":" + slug_title(title)
                if ":" in address and address != named:
                    raise Refused("address does not match the title slug")
                occupied = self.find_registration(named)
                prior = self.host_registration(agent, host, moment) if host is not None else None
                if prior is not None and self.registration_live(prior[1], moment):
                    named = self.refresh_registration(prior[1], title, moment, host_metadata=True)
                    token = prior[1]["token"]
                else:
                    if (
                        occupied is not None
                        and self.registration_live(occupied[1], moment)
                        and (host is not None or "host-session" in occupied[1])
                    ):
                        raise Refused(
                            "requested name or alias belongs to another live registration"
                        )
                    token = secrets.token_hex(16)
                    record = {
                        "agent": agent,
                        "name": title,
                        "macp": PROTOCOL,
                        "started": utc(started, precise=True),
                        "last-scan": utc(max(moment, started), precise=True),
                        "liveness": "1",
                        "token": token,
                        "test-only": "true" if args.test_only else "false",
                    }
                    reusable = prior or occupied
                    if reusable is not None:
                        if read_utc(reusable[1].get("started")) >= started:
                            raise Displaced(f"displaced by a newer {named}")
                        slot = reusable[1].get("storage", self.named(reusable[1]))
                    else:
                        slot = self.registration_slot(named)
                    if host is not None:
                        record["host-session"] = host
                    if host is not None or slot != named:
                        record["storage"] = slot
                    if project is not None:
                        record["project"] = project.key
                        projects.prepare_project(self, project)
                        projects.record_activity(self, record, project.key)
                    self.write_record(self.record_file(record), record)
        if args.json:
            print(json.dumps({"address": named, "token": token}))
        elif not args.token:
            print(token)

    def unregister(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token, allow_ended=True)
            self.record_file(record).unlink()
            directory = os.open(self.registry, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def move_watch_cursor(self, source: str, destination: str, token: str) -> None:
        path = self.state / (source + ".json")
        cursor = WatchCursor.read(path)
        if cursor is not None and cursor.generation == hashlib.sha256(token.encode()).hexdigest():
            path.replace(self.state / (destination + ".json"))

    def sessions(self) -> None:
        print("No.\tAgent\tName\tProject\tLast scan (UTC)\tStatus")
        for index, (_, entry) in enumerate(self.records(), 1):
            scan = entry.get("last-scan", "")
            status = []
            if "host-ended" in entry:
                status.append("host ended")
            else:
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
            fields = [entry.get(key, "") for key in ("agent", "name", "project")]
            print("\t".join([str(index), *fields, scan, ", ".join(status)]))

    def matches(self, address: str, record: Record, *, allow_legacy_bare: bool = False) -> bool:
        agent = record["agent"]
        if ":" in address and agent_of(address) == agent:
            try:
                if address != self.named(record) and (
                    not self.registration_live(record) or address not in self.aliases(record)
                ):
                    return False
                match = self.find_registration(address)
            except Refused:
                return False
            return match is not None and match[1].get("token") == record["token"]
        if allow_legacy_bare and address == agent:
            entries = [
                item
                for _, item in self.records()
                if item.get("agent") == agent
                and item.get("test-only") != "true"
                and "host-ended" not in item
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
                if self.matches(claim[0], record) or claim[0] == (
                    f"{record['agent']} ({record['name']})"
                ):
                    return "recipient"
        return None

    def participant_address(self, thread: Thread, record: Record, role: str, initiator: str) -> str:
        participant = initiator if role == "initiator" else thread.target
        if participant not in {"claude", "codex"}:
            return participant
        if role == "recipient":
            claim = thread.claim()
            if claim and claim[1] is not None and "." not in claim[0]:
                return claim[0]
            if claim and thread.legacy and ":" in claim[0] and self.matches(claim[0], record):
                return claim[0]
        return self.named(record)

    def body(self, args: argparse.Namespace) -> str:
        return Path(args.body_file).read_text(encoding="utf-8").rstrip("\n")

    def record_thread_activity(
        self, thread: Thread, messages: list[Message], record: Record
    ) -> str | None:
        key = thread.project(messages)
        if key is not None:
            projects.record_activity(self, record, key)
        return key

    @staticmethod
    def require_message_route(thread: Thread) -> None:
        if thread.seat_addressed:
            raise Refused("legacy seat-addressed threads are available for manual closure only")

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
        if project is not None:
            fields.append(("Project", project))
        return "".join(f"{key}: {value}\n" for key, value in fields) + "\n" + body + "\n"

    def open(self, args: argparse.Namespace) -> None:
        target = checked_address(args.to)
        topic = checked_slug(args.topic)
        body = self.body(args)
        identity = None
        if not args.global_message:
            directory = Path(args.project).expanduser() if args.project else Path.cwd()
            identity = projects.resolve_project(directory)
            if args.project and identity is None:
                raise Refused("--project must identify a Git repository")
        while True:
            with self.locked():
                record = self.current(args.address, args.token)
                sender = self.named(record)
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
                    if identity is not None:
                        projects.prepare_project(self, identity)
                        projects.record_activity(self, record, identity.key)
                    with tempfile.TemporaryDirectory(prefix=".macp-", dir=self.inbox) as staging:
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
                                project=identity.key if identity is not None else None,
                            ),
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
            self.require_message_route(thread)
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
            sender = self.participant_address(thread, record, role, initiator)
            claim = thread.claim() if thread.target in {"claude", "codex"} else None
            recipient = initiator if role == "recipient" else thread.target
            if role == "initiator" and claim and claim[1] is not None and "." not in claim[0]:
                recipient = claim[0]
            project = self.record_thread_activity(thread, messages, record)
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
            self.require_message_route(thread)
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
            sender = self.named(record)
            self.record_thread_activity(thread, messages, record)
            write_atomic(
                thread.path / "claimed-by", f"{sender} {args.token} {utc(now())}\n", exclusive=True
            )

    def release_claim(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
            thread = self.thread(args.thread)
            self.require_message_route(thread)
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
            self.record_thread_activity(thread, messages, record)
            (thread.path / "claimed-by").unlink()

    def authorize_close(
        self, args: argparse.Namespace, thread: Thread, messages: list[Message], record: Record
    ) -> None:
        if thread.seat_addressed:
            if (
                not args.operator_confirmed
                or ":" not in args.address
                or agent_of(thread.origin) != record["agent"]
            ):
                raise Refused(
                    "legacy seat-thread closure requires the originating agent's named registration and --operator-confirmed"
                )
        elif self.role(thread, messages, record) != "initiator":
            raise Refused("only the initiator may close the thread")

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
                self.authorize_close(args, closed, closed.messages(), record)
                return
            thread = self.thread(args.thread)
            messages = thread.messages()
            self.authorize_close(args, thread, messages, record)
            closing = closing_message(thread, messages)
            if closing is None:
                sender = self.participant_address(
                    thread, record, "initiator", thread.initiator(messages)
                )
                opening = next((item for item in messages if item.reference in {"—", "-"}), None)
                if opening is None:
                    raise Refused("thread is missing its opening message")
                project = self.record_thread_activity(thread, messages, record)
                self.publish(
                    thread,
                    messages,
                    sender,
                    thread.target,
                    opening.name,
                    "close",
                    body,
                    project=project,
                )
            else:
                self.record_thread_activity(thread, messages, record)
            thread.path.rename(self.inbox / closed_name)

    def clean(self, args: argparse.Namespace) -> None:
        with self.locked():
            record = self.current(args.address, args.token)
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
                        self.record_thread_activity(thread, messages, record)
                        thread.path.rename(thread.path.with_name(thread.path.name + ".closed"))
                    elif thread.closed and (
                        role == "recipient"
                        or (role == "initiator" and moment >= close.sent + timedelta(hours=1))
                    ):
                        self.record_thread_activity(thread, messages, record)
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
                except (OSError, Refused, ProjectError, UnicodeError) as error:
                    errors.append(f"{thread.path.name}: {error}")
            for path, entry in self.records():
                try:
                    supported = version(entry.get("macp", "1.0")) <= version(PROTOCOL)
                    stale = moment - read_utc(entry.get("last-scan")) > timedelta(hours=24)
                    if supported and stale and entry.get("token") != args.token:
                        (self.state / (path.name + ".json")).unlink(missing_ok=True)
                        path.unlink(missing_ok=True)
                    elif supported and "aliases" in entry and not self.registration_live(entry):
                        entry.pop("aliases")
                        self.write_record(path, entry)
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
            record = self.current(args.address, args.token)
            registry_path = self.record_file(record)
            self.refresh_liveness(record)
            scanned_at = record["last-scan"]
            self.write_record(registry_path, record)
            events = projects.release_events(self, record)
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
                if thread.seat_addressed:
                    continue
                try:
                    messages = thread.messages()
                    role = self.role(thread, messages, record)
                except (OSError, Refused, UnicodeError) as error:
                    events.append(event("error", thread.path.name, reason=str(error)))
                    continue
                if role:
                    self.scan_thread(thread, messages, role, events, timers)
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
            # A title refresh can rename a registration while its stdout is flushing.
            record = self.current_watch_record(args.address, args.token)
            self.state.mkdir(parents=True, exist_ok=True)
            registration = self.record_file(record).name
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
            self.current(args.address, args.token)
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

    def end_watch_host(self, args: argparse.Namespace) -> None:
        with self.locked():
            try:
                record = self.current_watch_record(args.address, args.token, allow_ended=True)
            except Displaced:
                return
            if "host-ended" not in record:
                record["host-ended"] = utc(now())
                record.pop("aliases", None)
                self.write_record(self.record_file(record), record)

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
                        if host_started is not None:
                            self.end_watch_host(args)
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
            except (OSError, Refused, ProjectError, UnicodeError, ValueError) as error:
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

    who = add("who", token=False)
    who.add_argument("--project")
    who.add_argument("--json", action="store_true")
    register = add("register")
    register.add_argument("--title")
    register.add_argument("--project")
    register.add_argument("--test-only", action="store_true")
    register.add_argument("--json", action="store_true")
    host = register.add_mutually_exclusive_group()
    host.add_argument("--host-session")
    host.add_argument("--detect-host", action="store_true")
    add("unregister")
    add("sessions", address=False, token=False)
    opening = add("open")
    opening.add_argument("--to", required=True)
    opening.add_argument("--topic", required=True)
    opening.add_argument("--body-file", required=True)
    opening_scope = opening.add_mutually_exclusive_group()
    opening_scope.add_argument("--project")
    opening_scope.add_argument("--global", dest="global_message", action="store_true")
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
    watch_duration = watch.add_mutually_exclusive_group()
    watch_duration.add_argument("--minutes", default=60, type=minutes_argument)
    watch_duration.add_argument("--host-pid", type=pid_argument)
    watch.add_argument("--until-event", action="store_true")
    projects.add_commands(commands)
    return cli


def main() -> int:
    args = parser().parse_args()
    root = Path(os.environ.get("MACP_HOME", "~/.macp")).expanduser()
    try:
        if args.command not in {"who", "active", "repo", "migrate"} and root.is_symlink():
            root = Path(os.path.realpath(root))
        macp = Macp(root)
        if args.command == "who":
            return projects.who(macp, args)
        if args.command in {"active", "repo", "migrate"}:
            return projects.run(macp, args)
        commands: dict[str, Callable[[], int | None]] = {
            "register": lambda: macp.register(args),
            "unregister": lambda: macp.unregister(args),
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
    except (
        Refused,
        ProjectError,
        codex_session.SessionError,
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
