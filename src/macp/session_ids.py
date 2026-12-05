"""Stable MACP session identities, title observations, and private reservations."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import secrets
import stat
import struct
import sys
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from macp.storage import Store

LEGACY_AGENT = r"(?:claude|codex)"
AGENTS = ("claude", "codex", "kiro")
AGENT = rf"(?:{'|'.join(AGENTS)})"
CANONICAL_ADDRESS = rf"{AGENT}:[a-f0-9]{{32}}"
_RESERVATION_NAME = re.compile(rf"({AGENT})-([a-f0-9]{{32}})\.json")
_PROJECT_LOCATOR = re.compile(r"[a-zA-Z0-9-]+")
_SOURCE_ID = re.compile(r"[a-f0-9]{64}")
_NATIVE_PROVIDER = {"claude": "claude-code", "codex": "codex", "kiro": "kiro"}
_STATUS = {"live", "idle", "retired", "displaced"}
_DOMAIN = b"macp:session-id:v2.1"
_METADATA_LIMIT = 8 * 1024 * 1024


class SessionIdError(ValueError):
    """A MACP session identity or its local evidence is invalid."""


def _agent(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(AGENT, value):
        raise SessionIdError("expected a MACP agent name")
    return value


def checked_address(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(CANONICAL_ADDRESS, value):
        raise SessionIdError("expected a canonical MACP session address")
    return value


def _has_controls(value: str) -> bool:
    return any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value)


def normalize_title(value: object) -> tuple[str, str]:
    """Return a case-preserving display title and the exact normalized lookup key."""
    if not isinstance(value, str) or not value.strip() or _has_controls(value):
        raise SessionIdError("session title must be a nonempty line without control characters")
    display = unicodedata.normalize("NFC", value.strip())
    return display, unicodedata.normalize("NFC", display.casefold())


def _object(value: object, fields: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != fields:
        raise SessionIdError("invalid fields in session routing evidence")
    return dict(value)


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise SessionIdError("invalid text in session routing evidence")
    return value


def _counter(value: object) -> int:
    if type(value) is not int or value < 0:
        raise SessionIdError("invalid counter in session routing evidence")
    return value


@dataclass(frozen=True)
class HostBinding:
    agent: str
    provider: str
    host_id: str = field(repr=False)
    project: str | None = field(default=None, repr=False)
    scope: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.provider != _NATIVE_PROVIDER[_agent(self.agent)]:
            raise SessionIdError("unexpected native provider for this agent")
        if (
            not isinstance(self.host_id, str)
            or not self.host_id
            or self.host_id != self.host_id.strip()
            or _has_controls(self.host_id)
            or len(self.host_id.encode("utf-8")) > 1024
        ):
            raise SessionIdError("invalid native session identity")
        if self.project is not None and (
            self.provider != "claude-code" or not _PROJECT_LOCATOR.fullmatch(self.project)
        ):
            raise SessionIdError("invalid native project locator")
        if self.scope is not None and (
            not _SOURCE_ID.fullmatch(self.scope)
            or self.provider == "claude-code"
            and self.project is None
        ):
            raise SessionIdError("invalid native provider scope fingerprint")

    @property
    def address(self) -> str:
        return hosted_address(self)

    def same_host(self, other: HostBinding) -> bool:
        return (self.agent, self.provider, self.host_id) == (
            other.agent,
            other.provider,
            other.host_id,
        )

    def wire(self) -> dict[str, object]:
        return {
            "agent": self.agent,
            "provider": self.provider,
            "host_id": self.host_id,
            "project": self.project,
            "scope": self.scope,
        }

    @classmethod
    def parse(cls, value: object) -> HostBinding:
        expected = {"agent", "provider", "host_id", "project"}
        if isinstance(value, dict) and "scope" in value:
            expected.add("scope")
        data = _object(value, expected)
        project = data["project"]
        scope = data.get("scope")
        return cls(
            _agent(data["agent"]),
            _text(data["provider"]),
            _text(data["host_id"]),
            None if project is None else _text(project),
            None if scope is None else _text(scope),
        )


def hosted_address(binding: HostBinding) -> str:
    fields = (binding.agent, binding.provider, binding.host_id)
    data = b"\0".join((_DOMAIN, *(value.encode("utf-8") for value in fields)))
    return f"{binding.agent}:{hashlib.sha256(data).digest()[:16].hex()}"


def generated_address(agent: str) -> str:
    return f"{_agent(agent)}:{secrets.token_hex(16)}"


@dataclass(frozen=True)
class TitleObservation:
    title: str
    updated_ns: int
    ordinal: int = 0
    source: str | None = None

    def __post_init__(self) -> None:
        display, _ = normalize_title(self.title)
        object.__setattr__(self, "title", display)
        _counter(self.updated_ns)
        _counter(self.ordinal)
        if self.source is not None and not _SOURCE_ID.fullmatch(self.source):
            raise SessionIdError("invalid native title source fingerprint")

    @property
    def order(self) -> tuple[int, int]:
        return self.updated_ns, self.ordinal

    def newer_than(self, previous: TitleObservation | None) -> bool:
        if previous is None:
            return True
        if self.updated_ns != previous.updated_ns:
            return self.updated_ns > previous.updated_ns
        return (
            self.source is not None
            and self.source == previous.source
            and self.ordinal > previous.ordinal
        )

    def wire(self) -> dict[str, object]:
        return {
            "title": self.title,
            "updated_ns": self.updated_ns,
            "ordinal": self.ordinal,
            "source": self.source,
        }

    @classmethod
    def parse(cls, value: object) -> TitleObservation:
        expected = {"title", "updated_ns", "ordinal"}
        if isinstance(value, dict) and "source" in value:
            expected.add("source")
        data = _object(value, expected)
        source = data.get("source")
        return cls(
            _text(data["title"]),
            _counter(data["updated_ns"]),
            _counter(data["ordinal"]),
            None if source is None else _text(source),
        )


@dataclass(frozen=True)
class Reservation:
    address: str
    title: str
    status: str = "idle"
    binding: HostBinding | None = None
    observation: TitleObservation | None = None

    def __post_init__(self) -> None:
        checked_address(self.address)
        display, _ = normalize_title(self.title)
        object.__setattr__(self, "title", display)
        if self.status not in _STATUS:
            raise SessionIdError("invalid session routing status")
        if self.binding is not None and self.address != self.binding.address:
            raise SessionIdError("session address disagrees with its native binding")
        if self.observation is not None and self.binding is None:
            raise SessionIdError("a provider title observation requires a native binding")

    def wire(self) -> bytes:
        from macp.storage import wire

        return wire(
            {
                "schema": 1,
                "address": self.address,
                "title": self.title,
                "status": self.status,
                "binding": None if self.binding is None else self.binding.wire(),
                "observation": None if self.observation is None else self.observation.wire(),
            }
        )

    @classmethod
    def parse(cls, value: object) -> Reservation:
        if isinstance(value, bytes):
            from macp.storage import StorageError, load

            try:
                value = load(value)
            except StorageError as error:
                raise SessionIdError("invalid session reservation JSON") from error
        data = _object(value, {"schema", "address", "title", "status", "binding", "observation"})
        if _counter(data["schema"]) != 1:
            raise SessionIdError("unsupported session reservation schema")
        binding, observation = data["binding"], data["observation"]
        return cls(
            checked_address(data["address"]),
            _text(data["title"]),
            _text(data["status"]),
            None if binding is None else HostBinding.parse(binding),
            None if observation is None else TitleObservation.parse(observation),
        )


def _store(root: Path) -> Store:
    from macp.storage import Store

    return Store(root)


def _reservation_path(address: str) -> str:
    return f"routing/ids/{checked_address(address).replace(':', '-', 1)}.json"


def read_reservation(root: Path, address: str) -> Reservation | None:
    raw = _store(root).read(_reservation_path(address))
    if raw is None:
        return None
    reservation = Reservation.parse(raw)
    if reservation.address != address:
        raise SessionIdError("session address disagrees with its reservation filename")
    return reservation


def reservations(root: Path, *, agent: str | None = None) -> Iterator[Reservation]:
    agent = _agent(agent) if agent is not None else None
    directory = _store(root).path("routing/ids")
    if not directory.exists():
        return
    if not directory.is_dir():
        raise SessionIdError("session reservation path is not a directory")
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or (
            agent is not None and not path.name.startswith(f"{agent}-")
        ):
            continue
        filename = _RESERVATION_NAME.fullmatch(path.name)
        if filename is None:
            raise SessionIdError("invalid session reservation filename")
        reservation = read_reservation(root, f"{filename[1]}:{filename[2]}")
        if reservation is not None:
            yield reservation


def _match_binding(current: Reservation, binding: HostBinding | None) -> None:
    if current.binding is None and binding is None:
        return
    if current.binding is None or binding is None or not current.binding.same_host(binding):
        raise SessionIdError("session address collides with a different reserved identity")


def find_binding(root: Path, binding: HostBinding) -> Reservation | None:
    reservation = read_reservation(root, binding.address)
    if reservation is not None:
        _match_binding(reservation, binding)
    return reservation


def write_reservation(root: Path, reservation: Reservation, *, exclusive: bool = False) -> None:
    """Publish a reservation with the caller holding the shared MACP writer lock."""
    current = read_reservation(root, reservation.address)
    if current is not None:
        _match_binding(current, reservation.binding)
    store = _store(root)
    store.install(
        store.path(_reservation_path(reservation.address)),
        reservation.wire(),
        exclusive=exclusive or current is None,
    )


def allocate_reservation(
    root: Path,
    agent: str,
    title: str,
    *,
    binding: HostBinding | None = None,
    observation: TitleObservation | None = None,
) -> Reservation:
    """Select a new reservation or open the matching hosted one under the caller's lock."""
    agent = _agent(agent)
    if binding is not None:
        if binding.agent != agent:
            raise SessionIdError("session agent disagrees with its native binding")
        return find_binding(root, binding) or Reservation(
            binding.address, title, binding=binding, observation=observation
        )
    while True:
        address = generated_address(agent)
        if read_reservation(root, address) is None:
            return Reservation(address, title)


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


def native_source_fingerprint(descriptor: int, info: os.stat_result) -> str | None:
    # Darwin supplies birth time through fstat. Linux statx reaches the same open file.
    born = _birth_ns(Path(f"/proc/self/fd/{descriptor}"), info)
    if born is None:
        return None
    identity = f"{info.st_dev}:{info.st_ino}:{born}".encode()
    return hashlib.sha256(b"macp:native-title-source:v2.1\0" + identity).hexdigest()


def metadata_snapshot(
    path: Path, *, dir_fd: int | None = None
) -> tuple[int, bytes, str | None] | None:
    """Read a bounded tail of one regular provider file without following its final link."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        with os.fdopen(descriptor, "rb") as source:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                return None
            offset = max(0, before.st_size - _METADATA_LIMIT)
            source.seek(offset)
            data = source.read(_METADATA_LIMIT + 1)
            after = os.fstat(descriptor)
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return None
            fingerprint = native_source_fingerprint(descriptor, after)
    except OSError:
        return None
    if offset:
        discarded, separator, data = data.partition(b"\n")
        offset += len(discarded) + len(separator)
    return offset, data, fingerprint
