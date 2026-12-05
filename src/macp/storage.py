"""Durable storage primitives for MACP session and mailbox records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from macp.session_ids import CANONICAL_ADDRESS, LEGACY_AGENT

Json = dict[str, object]
KEY = r"[a-f0-9]{64}"
ID = r"[a-f0-9]{32}"
LEGACY_ADDRESS = rf"{LEGACY_AGENT}:[a-z0-9]+(?:-[a-z0-9]+)*"
SESSION_ADDRESS = CANONICAL_ADDRESS
ADDRESS = rf"(?:{SESSION_ADDRESS}|{LEGACY_ADDRESS})"


class StorageError(Exception):
    """A mailbox or session record could not be safely read or written."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wire(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True) + "\n").encode()


def object_value(value: object) -> Json:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise StorageError("expected a JSON object in guarded state")
    return dict(value)


def load(raw: bytes) -> Json:
    try:
        return object_value(json.loads(raw, object_pairs_hook=_unique_object))
    except (UnicodeError, ValueError) as error:
        raise StorageError("invalid JSON in guarded state") from error


def _unique_object(pairs: list[tuple[str, object]]) -> Json:
    if len(dict(pairs)) != len(pairs):
        raise StorageError("duplicate JSON fields in guarded state")
    return dict(pairs)


def fields(value: Json, names: set[str]) -> None:
    if value.keys() != names:
        raise StorageError("unexpected fields in guarded state")


def text(value: object) -> str:
    if type(value) is not str:
        raise StorageError("expected a string in guarded state")
    return value


def natural(value: object) -> int:
    if type(value) is not int or value < 0:
        raise StorageError("expected a nonnegative integer in guarded state")
    return value


def match(value: object, pattern: str) -> str:
    checked = text(value)
    if not re.fullmatch(pattern, checked):
        raise StorageError("invalid identifier in guarded state")
    return checked


@dataclass(frozen=True)
class Actor:
    address: str
    generation: str
    liveness: int

    @property
    def agent(self) -> str:
        return self.address.split(":", 1)[0]

    def same_generation(self, other: Actor) -> bool:
        return (self.agent, self.generation) == (other.agent, other.generation)

    def same_registration(self, other: Actor) -> bool:
        return self.same_generation(other) and self.liveness == other.liveness

    @classmethod
    def parse(cls, value: object) -> Actor:
        data = object_value(value)
        fields(data, {"address", "generation", "liveness"})
        actor = cls(
            match(data["address"], ADDRESS),
            match(data["generation"], KEY),
            natural(data["liveness"]),
        )
        if not actor.liveness:
            raise StorageError("invalid registration liveness epoch")
        return actor


def _safe_path(path: str) -> bool:
    return bool(path) and all(
        part and not part.startswith(".") and "\x00" not in part for part in path.split("/")
    )


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, name: str) -> Path:
        if not _safe_path(name):
            raise StorageError("unsafe guarded path")
        if self.root.is_symlink():
            raise StorageError("symlinked MACP runtime")
        path = self.root
        for part in name.split("/"):
            path = path / part
            if path.is_symlink():
                raise StorageError(f"symlinked guarded path: {name}")
        return path

    def read(self, name: str) -> bytes | None:
        path = self.path(name)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise StorageError(f"expected a regular file: {name}")
        return path.read_bytes()

    def require(self, name: str) -> bytes:
        raw = self.read(name)
        if raw is None:
            raise StorageError(f"missing guarded file: {name}")
        return raw

    def mkdir(self, path: Path) -> None:
        if path != self.root and not path.exists():
            self.mkdir(path.parent)
            path.mkdir(mode=0o700)
            fsync_dir(path.parent)
        if path.is_symlink() or not path.is_dir():
            raise StorageError(f"unsafe guarded directory: {path.name}")

    def install(self, path: Path, data: bytes, *, exclusive: bool = False) -> None:
        self.mkdir(path.parent)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".macp-", delete=False) as out:
            stage = Path(out.name)
            try:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
                out.close()
                if exclusive:
                    os.link(stage, path, follow_symlinks=False)
                else:
                    stage.replace(path)
                fsync_dir(path.parent)
            finally:
                stage.unlink(missing_ok=True)
