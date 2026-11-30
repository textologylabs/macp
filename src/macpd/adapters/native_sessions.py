"""Read only bounded, provider-authored events from a selected native session."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO, TypeGuard
from uuid import UUID

MAX_ROW = 1024 * 1024
MAX_NEW_BYTES = 8 * 1024 * 1024
MAX_REPLY_BYTES = 16 * 1024


class TranscriptWindowExpired(ValueError):
    """An otherwise exact transcript has moved beyond the bounded collection window."""


@dataclass(frozen=True)
class Candidate:
    host: str
    session_id: str
    title: str
    workspace: str
    version: str
    path: str
    device: int
    inode: int

    @property
    def id(self) -> str:
        parts: tuple[str, ...] = (self.host, self.path, self.session_id)
        if self.host == "kiro":
            parts += (self.workspace,)
        value = "\0".join(parts)
        return hashlib.sha256(value.encode()).hexdigest()

    @property
    def surface(self) -> str:
        return {
            "codex": "Codex session transcript",
            "claude": "Claude Code session transcript",
            "kiro": "Kiro CLI conversation store",
        }[self.host]

    def private_record(self) -> dict[str, Any]:
        return asdict(self)

    def public_record(self) -> dict[str, str]:
        return {
            "id": self.id,
            "host": self.host,
            "title": self.title,
            "workspace": self.workspace,
            "sessionId": self.session_id,
            "surface": self.surface,
            "status": "ready",
        }


def _uuid(value: Any) -> TypeGuard[str]:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _visible(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(letter for letter in value if letter.isprintable())[:limit]


@contextmanager
def native_file(path: Path) -> Iterator[BinaryIO]:
    # Walk without following replaced directories or transcript symlinks.
    path = path.absolute()
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in path.parts[1:-1]:
            if name in (".", ".."):
                raise ValueError("Invalid transcript path")
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o022
            ):
                raise PermissionError("Unsafe native transcript")
            yield file
    finally:
        os.close(directory)


def _rows(file: BinaryIO, end: int, *, start: int = 0) -> Iterator[dict[str, Any]]:
    file.seek(start)
    while file.tell() < end:
        line = file.readline(min(MAX_ROW + 1, end - file.tell()))
        if not line:
            return
        if not line.endswith(b"\n"):
            # Never interpret the suffix of an oversized or partially written event.
            if len(line) > MAX_ROW:
                while file.tell() < end and not line.endswith(b"\n"):
                    line = file.readline(min(MAX_ROW, end - file.tell()))
            continue
        if len(line) > MAX_ROW:
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            yield data


def _tail(file: BinaryIO, size: int, budget: int) -> int:
    start = max(0, size - budget)
    if start == 0:
        return 0
    file.seek(start - 1)
    return start if file.read(1) == b"\n" else start + len(file.readline(budget))


def _entries(path: Path, *, directories: bool, cap: int) -> list[Path]:
    # This is enumeration only. Every content open also checks the full ancestry.
    try:
        if path.is_symlink():
            return []
        with os.scandir(path) as entries:
            return sorted(
                (
                    Path(item.path)
                    for item in islice(entries, cap)
                    if (
                        item.is_dir(follow_symlinks=False)
                        if directories
                        else item.is_file(follow_symlinks=False)
                    )
                ),
                reverse=True,
            )
    except OSError:
        return []


def _candidate(path: Path, host: str, titles: dict[str, str]) -> Candidate | None:
    with native_file(path) as file:
        info = os.fstat(file.fileno())
        ident: Any = ""
        workspace: Any = ""
        version: Any = ""
        title = ""
        for row in islice(_rows(file, min(info.st_size, 256 * 1024)), 64):
            if host == "codex":
                payload = _object(row.get("payload"))
                if row.get("type") != "session_meta" or payload.get("parent_thread_id"):
                    return None
                ident = payload.get("id")
                if not _uuid(ident) or not path.stem.endswith("-" + ident):
                    return None
                if payload.get("session_id", ident) != ident:
                    return None
                workspace, version = payload.get("cwd"), payload.get("cli_version")
                title = titles.get(ident, "")
                break
            ident = path.stem
            if (
                row.get("type") != "user"
                or row.get("sessionId") != ident
                or row.get("isSidechain") is not False
                or row.get("isMeta")
            ):
                continue
            workspace, version = row.get("cwd"), row.get("version")
            break
        if not (
            _uuid(ident)
            and isinstance(workspace, str)
            and len(workspace) <= 4096
            and Path(workspace).is_absolute()
            and _visible(version, 64)
        ):
            return None
        if host == "claude":
            custom_title = auto_title = ""
            start = _tail(file, info.st_size, 128 * 1024)
            for row in _rows(file, info.st_size, start=start):
                if row.get("sessionId") != ident:
                    continue
                if row.get("type") == "custom-title":
                    custom_title = _visible(row.get("customTitle"), 180)
                elif row.get("type") == "ai-title":
                    auto_title = _visible(row.get("aiTitle"), 180)
            title = custom_title or auto_title
        return Candidate(
            host,
            ident,
            title or f"{host.title()} conversation",
            workspace,
            _visible(version, 64),
            str(path),
            info.st_dev,
            info.st_ino,
        )


def discover(home: Path) -> tuple[list[Candidate], list[dict[str, str]]]:
    codex = home / ".codex"
    titles: dict[str, str] = {}
    try:
        with native_file(codex / "session_index.jsonl") as file:
            size = os.fstat(file.fileno()).st_size
            for row in _rows(file, size, start=_tail(file, size, 256 * 1024)):
                title = _visible(row.get("thread_name"), 180)
                if _uuid(row.get("id")) and title:
                    titles[row["id"]] = title
    except OSError:
        pass

    def codex_paths() -> Iterator[Path]:
        for year in _entries(codex / "sessions", directories=True, cap=16)[:3]:
            for month in _entries(year, directories=True, cap=16)[:4]:
                for day in _entries(month, directories=True, cap=35)[:10]:
                    yield from _entries(day, directories=False, cap=200)

    def claude_paths() -> Iterator[Path]:
        projects = _entries(home / ".claude" / "projects", directories=True, cap=100)

        def modified(path: Path) -> int:
            try:
                return path.lstat().st_mtime_ns
            except OSError:
                return 0

        for project in sorted(projects, key=modified, reverse=True)[:12]:
            yield from sorted(
                _entries(project, directories=False, cap=100), key=modified, reverse=True
            )[:24]

    candidates = []
    unavailable: list[dict[str, str]] = []
    for host, paths in (("codex", codex_paths()), ("claude", claude_paths())):
        found: dict[str, Candidate | None] = {}
        for path in islice((path for path in paths if path.suffix == ".jsonl"), 48):
            if not re.search(r"[0-9a-f-]{36}\.jsonl$", path.name):
                continue
            try:
                candidate = _candidate(path, host, titles)
            except (OSError, ValueError):
                continue
            if candidate:
                found[candidate.session_id] = (
                    candidate if candidate.session_id not in found else None
                )
        available = [candidate for candidate in found.values() if candidate]
        candidates.extend(available[:20])
        if not available:
            unavailable.append(
                {
                    "host": host,
                    "reason": "Open a local conversation and send a first message. No readable exact session was found at the default host location.",
                }
            )
    from . import kiro_host

    try:
        kiro_candidates = kiro_host.discover(home)
    except (OSError, ValueError):
        kiro_candidates = []
    if kiro_candidates:
        candidates.extend(kiro_candidates)
    else:
        unavailable.append(
            {
                "host": "kiro",
                "reason": "Sign in to Kiro CLI, open a conversation in the intended workspace, and send a first prompt. No readable exact session was found in the supported local Kiro store.",
            }
        )
    return candidates, unavailable


@contextmanager
def _selected(candidate: Candidate) -> Iterator[tuple[BinaryIO, int]]:
    with native_file(Path(candidate.path)) as file:
        info = os.fstat(file.fileno())
        if (info.st_dev, info.st_ino) != (candidate.device, candidate.inode):
            raise PermissionError("The selected native transcript was replaced")
        yield file, info.st_size


def boundary(candidate: Candidate) -> int:
    if candidate.host == "kiro":
        from . import kiro_host

        return kiro_host.boundary(candidate)
    with _selected(candidate) as (_, size):
        return size


def _text(content: Any, block_type: str) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"]
        for block in map(_object, content)
        if block.get("type") == block_type and isinstance(block.get("text"), str)
    )


def _codex_answer(
    rows: Iterator[dict[str, Any]],
    matches: Callable[[str], bool],
    marker: str,
) -> str | None:
    authored = False
    for row in rows:
        value = _object(row.get("payload"))
        if row.get("type") != "response_item" or value.get("type") != "message":
            continue
        if value.get("role") == "user":
            authored = matches(_text(value.get("content"), "input_text"))
        if authored and value.get("role") == "assistant" and value.get("phase") == "final_answer":
            answer = _text(value.get("content"), "output_text").strip()
            if answer == marker or answer.startswith(marker + "\n"):
                return answer
    return None


def _claude_answer(
    rows: Iterator[dict[str, Any]],
    candidate: Candidate,
    matches: Callable[[str], bool],
    marker: str | None,
) -> str | None:
    chain: set[str] = set()
    for row in rows:
        value = _object(row.get("message"))
        uid = row.get("uuid")
        if (
            row.get("sessionId") != candidate.session_id
            or row.get("isSidechain") is not False
            or not _uuid(uid)
            or row.get("isMeta")
        ):
            continue
        parent = row.get("parentUuid")
        follows_prompt = _uuid(parent) and parent in chain
        if row.get("type") == "user" and value.get("role") == "user":
            chain = {uid} if matches(_text(value.get("content"), "text")) else set()
        elif row.get("type") == "attachment" and follows_prompt:
            chain.add(uid)
        elif (
            row.get("type") == "assistant"
            and value.get("role") == "assistant"
            and follows_prompt
            and value.get("model") not in (None, "<synthetic>")
            and row.get("madeBy", "model") == "model"
        ):
            chain.add(uid)
            answer = _text(value.get("content"), "text").strip()
            if (
                value.get("stop_reason") == "end_turn"
                and answer
                and (marker is None or answer == marker or answer.startswith(marker + "\n"))
            ):
                return answer
    return None


def response(candidate: Candidate, offset: int, prompt: str, marker: str | None) -> str | None:
    return _response(candidate, offset, lambda observed: observed == prompt, marker)


def response_by_digest(
    candidate: Candidate,
    offset: int,
    prompt_digest: str,
    marker: str | None,
) -> str | None:
    """Use the same exact-turn evidence without retaining the original prompt text."""
    if not re.fullmatch(r"[a-f0-9]{64}", prompt_digest):
        raise ValueError("A SHA-256 prompt digest is required")

    def matches(observed: str) -> bool:
        try:
            return hashlib.sha256(observed.encode("utf-8")).hexdigest() == prompt_digest
        except UnicodeEncodeError:
            return False

    return _response(candidate, offset, matches, marker)


def _response(
    candidate: Candidate,
    offset: int,
    matches: Callable[[str], bool],
    marker: str | None,
) -> str | None:
    if candidate.host != "claude" and marker is None:
        raise ValueError("A reply marker is required on this host")
    if candidate.host == "kiro":
        from . import kiro_host

        assert marker is not None
        return kiro_host.response_matching(candidate, offset, matches, marker)
    with _selected(candidate) as (file, size):
        if size < offset:
            raise ValueError("The selected transcript was truncated")
        if size - offset > MAX_NEW_BYTES:
            raise TranscriptWindowExpired(
                "The selected transcript moved beyond the collection window"
            )
        if offset:
            file.seek(offset - 1)
            if file.read(1) != b"\n":
                offset += len(file.readline(size - offset))
        rows = _rows(file, size, start=offset)
        answer = (
            _codex_answer(rows, matches, marker)
            if candidate.host == "codex" and marker is not None
            else _claude_answer(rows, candidate, matches, marker)
        )
        return answer if answer and len(answer.encode("utf-8")) <= MAX_REPLY_BYTES else None
