"""Durable storage for scoped MACP ownership transitions."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

Json = dict[str, object]
KEY = r"[a-f0-9]{64}"
ID = r"[a-f0-9]{32}"
ADDRESS = r"(?:claude|codex):[a-z0-9]+(?:-[a-z0-9]+)*"
SESSION_ADDRESS = r"(?:claude|codex):[a-f0-9]{32}"
REPO_OPERATIONS = {"claim", "unclaim", "release", "cancel-release", "take"}
LEGACY_TARGET = re.compile(r"seat|roster|(?:handover|switches|activity|archive)/.+")


class ProjectError(Exception):
    """A guarded repository operation could not safely complete."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wire(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True) + "\n").encode()


def object_value(value: object) -> Json:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ProjectError("expected a JSON object in guarded state")
    return dict(value)


def load(raw: bytes) -> Json:
    try:
        return object_value(json.loads(raw, object_pairs_hook=_unique_object))
    except (UnicodeError, ValueError) as error:
        raise ProjectError("invalid JSON in guarded state") from error


def _unique_object(pairs: list[tuple[str, object]]) -> Json:
    if len(dict(pairs)) != len(pairs):
        raise ProjectError("duplicate JSON fields in guarded state")
    return dict(pairs)


def fields(value: Json, names: set[str]) -> None:
    if value.keys() != names:
        raise ProjectError("unexpected fields in guarded state")


def text(value: object) -> str:
    if type(value) is not str:
        raise ProjectError("expected a string in guarded state")
    return value


def natural(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ProjectError("expected a nonnegative integer in guarded state")
    return value


def match(value: object, pattern: str) -> str:
    checked = text(value)
    if not re.fullmatch(pattern, checked):
        raise ProjectError("invalid identifier in guarded state")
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
            raise ProjectError("invalid registration liveness epoch")
        return actor


def _blob(data: bytes | None) -> Json | None:
    if data is None:
        return None
    return {"base64": base64.b64encode(data).decode("ascii"), "sha256": sha(data)}


def _unblob(value: object) -> bytes | None:
    if value is None:
        return None
    data = object_value(value)
    fields(data, {"base64", "sha256"})
    try:
        decoded = base64.b64decode(text(data["base64"]), validate=True)
    except (ValueError, binascii.Error) as error:
        raise ProjectError("invalid staged bytes") from error
    if sha(decoded) != match(data["sha256"], KEY):
        raise ProjectError("staged bytes do not match their digest")
    return decoded


@dataclass(frozen=True)
class Change:
    path: str
    before: bytes | None
    after: bytes | None

    @classmethod
    def parse(cls, value: object) -> Change:
        data = object_value(value)
        fields(data, {"path", "before", "after"})
        return cls(text(data["path"]), _unblob(data["before"]), _unblob(data["after"]))

    def wire(self) -> Json:
        return {"path": self.path, "before": _blob(self.before), "after": _blob(self.after)}


def _safe_path(path: str) -> bool:
    return bool(path) and all(
        part and not part.startswith(".") and "\x00" not in part for part in path.split("/")
    )


@dataclass(frozen=True)
class Journal:
    id: str
    scope: str
    operation: str
    actor: Actor
    expect_revision: int
    revision: int
    intent: str
    changes: list[Change]

    def wire(self) -> bytes:
        return wire(
            {
                "id": self.id,
                "scope": self.scope,
                "operation": self.operation,
                "actor": asdict(self.actor),
                "expect_revision": self.expect_revision,
                "revision": self.revision,
                "intent": self.intent,
                "changes": [item.wire() for item in self.changes],
            }
        )

    @classmethod
    def parse(cls, raw: bytes, scope: str) -> Journal:
        data = load(raw)
        fields(
            data,
            {
                "id",
                "scope",
                "operation",
                "actor",
                "expect_revision",
                "revision",
                "intent",
                "changes",
            },
        )
        if not isinstance(data["changes"], list) or data["scope"] != scope:
            raise ProjectError("pending transaction scope or changes are invalid")
        staged = cls(
            match(data["id"], ID),
            scope,
            text(data["operation"]),
            Actor.parse(data["actor"]),
            natural(data["expect_revision"]),
            natural(data["revision"]),
            match(data["intent"], KEY),
            [Change.parse(item) for item in data["changes"]],
        )
        staged.validate()
        return staged

    def validate(self) -> None:
        paths = [change.path for change in self.changes]
        if not paths or len(paths) != len(set(paths)) or not all(map(_safe_path, paths)):
            raise ProjectError("invalid pending transaction paths")
        advanced = self.revision == self.expect_revision + 1
        if self.scope == "active":
            valid = self.operation == "set" and paths == ["active-agent.json"] and advanced
        elif self.scope == "migration":
            valid = (
                self.operation == "migrate"
                and self.expect_revision == 0
                and advanced
                and (
                    paths[-3:] == ["seat", "active-agent.json", "migration.json"]
                    and paths[0] == "legacy/seat"
                    and all(
                        path.startswith("legacy/")
                        and LEGACY_TARGET.fullmatch(path.removeprefix("legacy/"))
                        for path in paths[:-3]
                    )
                )
            )
        elif re.fullmatch(rf"repo-{KEY}", self.scope):
            project = self.scope.removeprefix("repo-")
            valid = (
                self.operation in REPO_OPERATIONS
                and paths[0] == f"projects/{project}/identity.json"
                and paths[-1] == f"projects/{project}/ownership.json"
                and all(
                    re.fullmatch(
                        rf"projects/{project}/(?:identity\.json|ownership\.json|claims/{KEY}\.json|lapses/{ID}\.json)",
                        path,
                    )
                    for path in paths
                )
                and (
                    advanced
                    or self.revision == self.expect_revision
                    and self.operation in {"claim", "unclaim"}
                    and self.changes[-1].before == self.changes[-1].after
                )
            )
        else:
            valid = False
        if not valid:
            raise ProjectError("pending transaction has unsafe scoped destinations or revision")


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root: Path, checkpoint: Callable[[str], None]) -> None:
        self.root = root
        self.checkpoint = checkpoint

    def path(self, name: str) -> Path:
        if not _safe_path(name):
            raise ProjectError("unsafe guarded path")
        if self.root.is_symlink():
            raise ProjectError("symlinked MACP runtime")
        path = self.root
        for part in name.split("/"):
            path = path / part
            if path.is_symlink():
                raise ProjectError(f"symlinked guarded path: {name}")
        return path

    def read(self, name: str) -> bytes | None:
        path = self.path(name)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise ProjectError(f"expected a regular file: {name}")
        return path.read_bytes()

    def require(self, name: str) -> bytes:
        raw = self.read(name)
        if raw is None:
            raise ProjectError(f"missing guarded file: {name}")
        return raw

    def mkdir(self, path: Path) -> None:
        if path != self.root and not path.exists():
            self.mkdir(path.parent)
            path.mkdir(mode=0o700)
            fsync_dir(path.parent)
        if path.is_symlink() or not path.is_dir():
            raise ProjectError(f"unsafe guarded directory: {path.name}")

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

    def pending(self, scope: str) -> Journal | None:
        directory = self.path(f"transactions/{scope}/pending")
        if not directory.exists():
            return None
        if not directory.is_dir():
            raise ProjectError("pending transaction path is not a directory")
        return Journal.parse(self.require(f"transactions/{scope}/pending/manifest.json"), scope)

    def validate_targets(self, journal: Journal) -> None:
        for change in journal.changes:
            value = self.read(change.path)
            if value != change.before and value != change.after:
                raise ProjectError(f"unexpected third file state: {change.path}")

    def completed(self, scope: str, transaction: str) -> Actor | None:
        raw = self.read(f"transactions/{scope}/receipts/{match(transaction, ID)}.json")
        return None if raw is None else Actor.parse(load(raw))

    def apply(self, journal: Journal) -> None:
        journal.validate()
        self.validate_targets(journal)
        receipt = f"transactions/{journal.scope}/receipts/{journal.id}.json"
        recorded_actor = self.completed(journal.scope, journal.id)
        if recorded_actor is not None and recorded_actor != journal.actor:
            raise ProjectError("completed transaction actor disagrees with its journal")
        for change in journal.changes:
            value = self.read(change.path)
            destination = self.path(change.path)
            if value == change.after:
                if change.before != change.after:
                    fsync_dir(destination.parent)
                continue
            if value != change.before:
                raise ProjectError(f"unexpected third file state: {change.path}")
            if change.after is None:
                destination.unlink()
                fsync_dir(destination.parent)
            else:
                self.install(destination, change.after, exclusive=change.before is None)
            self.checkpoint(f"after-write:{change.path}")
        if recorded_actor is None:
            self.install(self.path(receipt), wire(asdict(journal.actor)), exclusive=True)
            self.checkpoint(f"after-write:{receipt}")
        self.checkpoint("before-clear")
        pending = self.path(f"transactions/{journal.scope}/pending")
        with tempfile.TemporaryDirectory(prefix=".macp-retired-", dir=pending.parent) as retired:
            pending.rename(Path(retired) / "record")
            fsync_dir(pending.parent)
            self.checkpoint("after-clear")

    def prepare(self, journal: Journal, before_stage: Callable[[], None] | None = None) -> None:
        journal.validate()
        self.validate_targets(journal)
        self.checkpoint("before-prepare")
        if before_stage is not None:
            before_stage()
        pending = self.path(f"transactions/{journal.scope}/pending")
        self.mkdir(pending.parent)
        with tempfile.TemporaryDirectory(prefix=".macp-prepared-", dir=pending.parent) as stage:
            staged = Path(stage) / "record"
            self.install(staged / "manifest.json", journal.wire(), exclusive=True)
            if pending.exists():
                raise ProjectError("a scoped transaction is already pending")
            staged.rename(pending)
            fsync_dir(pending.parent)
        self.checkpoint("after-prepare")
        self.apply(journal)
