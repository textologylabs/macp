"""Registration evidence and shared locking for mailbox operations."""

from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from macp import WIRE_VERSION
from macp.storage import ID, Actor, StorageError, match, sha

if TYPE_CHECKING:
    from macp.cli import Macp, Record

UTC = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
PRECISE_UTC = UTC.removesuffix("Z") + r"(?:\.\d{1,6})?Z"
LIVE_FOR = timedelta(hours=1)


def now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(moment: datetime) -> str:
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(PRECISE_UTC, value):
        raise StorageError("expected a canonical UTC timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise StorageError("invalid UTC timestamp") from error


@dataclass(frozen=True)
class Registration:
    actor: Actor
    started: datetime
    scanned: datetime
    ended: bool
    current_protocol: bool

    @classmethod
    def parse(cls, address: str, record: Record, *, protocol: str = WIRE_VERSION) -> Registration:
        try:
            token = match(record.get("token"), ID)
            liveness = int(match(record.get("liveness", "1"), r"[1-9][0-9]*"))
            started, scanned = (
                parse_timestamp(record.get("started")),
                parse_timestamp(record.get("last-scan")),
            )
            ended = record.get("host-ended")
            if ended is not None:
                parse_timestamp(ended)
            if scanned < started or record.get("test-only", "false") not in {"true", "false"}:
                raise StorageError("contradictory registration timestamps or role")
            current = record.get("macp") == protocol and record.get("test-only") != "true"
            return cls(
                Actor(address, sha(token.encode()), liveness),
                started,
                scanned,
                ended is not None,
                current,
            )
        except (StorageError, ValueError) as error:
            raise StorageError(f"malformed registration evidence: {address}") from error

    def live(self, clock: datetime) -> bool:
        return self.current_protocol and not self.ended and self.scanned >= clock - LIVE_FOR


@contextmanager
def read_locked(macp: Macp) -> Iterator[None]:
    if macp.root.is_symlink() or macp.registry.is_symlink():
        raise StorageError("symlinked MACP runtime or registry")
    if not macp.registry.exists():
        yield
        return
    descriptor = os.open(macp.registry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)
