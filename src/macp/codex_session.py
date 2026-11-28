"""Discover the calling Codex thread from local metadata."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from macp.session_ids import (
    HostBinding,
    SessionIdError,
    TitleObservation,
    metadata_snapshot,
    native_source_fingerprint,
)

_MISSING_TIME = datetime.min.replace(tzinfo=timezone.utc)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class SessionError(Exception):
    """The current host metadata could not identify a Codex session."""


def _usable(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and value.splitlines() == [value]
        and all(ord(character) >= 32 and ord(character) != 127 for character in value)
    )


def _updated(value: object) -> datetime:
    if not isinstance(value, str):
        return _MISSING_TIME
    # Codex may write finer precision than datetime stores. Normalize for Python 3.10.
    stamp = re.sub(
        r"\.(\d+)(?=Z|[+-]\d{2}:\d{2}$)",
        lambda match: "." + match[1][:6].ljust(6, "0"),
        value,
    )
    try:
        parsed = datetime.fromisoformat(
            stamp.removesuffix("Z") + "+00:00" if stamp.endswith("Z") else stamp
        )
    except ValueError:
        return _MISSING_TIME
    return parsed if parsed.tzinfo is not None else _MISSING_TIME


def _latest_title(index: Path, identity: str) -> str | None:
    latest: tuple[datetime, int, str] | None = None
    try:
        with index.open(encoding="utf-8") as entries:
            for ordinal, line in enumerate(entries):
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # Index publication can leave a partial final line temporarily.
                if not isinstance(entry, dict) or entry.get("id") != identity:
                    continue
                title = entry.get("thread_name")
                if not isinstance(title, str) or not _usable(title):
                    continue
                candidate = _updated(entry.get("updated_at")), ordinal, title
                if latest is None or candidate > latest:
                    latest = candidate
    except (OSError, UnicodeError):
        return None
    return latest[2] if latest is not None else None


def _calling_id() -> str:
    identity = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")
    if identity is None or not _usable(identity) or len(identity) > 256:
        raise SessionError("Codex has no usable local thread ID; pass --host-session explicitly")
    return identity


def _home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def detect(title_override: str | None = None) -> tuple[str, str]:
    """Return the title and opaque identity of the exact local Codex thread."""
    identity = _calling_id()
    if title_override is not None:
        if not _usable(title_override):
            raise SessionError("Codex title must be a nonempty single line")
        return title_override, identity

    title = _latest_title(_home() / "session_index.jsonl", identity)
    if title is None:
        raise SessionError("Codex has no title for this thread in its local index; pass --title")
    return title, identity


def calling_binding() -> HostBinding:
    """Identify the calling Codex conversation even if its title is unavailable."""
    identity = _calling_id()
    scope = None
    try:
        directory = os.open(_home(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            scope = native_source_fingerprint(directory, os.fstat(directory))
        finally:
            os.close(directory)
    except (OSError, RuntimeError):
        pass
    try:
        return HostBinding("codex", "codex", identity, scope=scope)
    except SessionIdError as error:
        raise SessionError("Codex has no usable local thread ID") from error


def _updated_ns(value: object) -> int:
    updated = _updated(value)
    if updated < _EPOCH:
        return 0
    elapsed = updated - _EPOCH
    fraction = (
        re.search(r"\.(\d+)(?=Z|[+-]\d{2}:\d{2}$)", value) if isinstance(value, str) else None
    )
    nanos = int(fraction[1][:9].ljust(9, "0")[6:]) if fraction else 0
    return (
        (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000_000
        + elapsed.microseconds * 1000
        + nanos
    )


def observe_title(binding: HostBinding) -> TitleObservation | None:
    """Observe the latest exact known thread title without changing native or MACP state."""
    if binding.provider != "codex" or binding.scope is None:
        return None
    try:
        directory = os.open(_home(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (OSError, RuntimeError):
        return None
    try:
        if native_source_fingerprint(directory, os.fstat(directory)) != binding.scope:
            return None
        snapshot = metadata_snapshot(Path("session_index.jsonl"), dir_fd=directory)
    except OSError:
        return None
    finally:
        os.close(directory)
    if snapshot is None:
        return None
    offset, data, source = snapshot
    latest: TitleObservation | None = None
    for line in data.splitlines(keepends=True):
        ordinal = offset
        offset += len(line)
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or entry.get("id") != binding.host_id:
            continue
        title = entry.get("thread_name")
        if not isinstance(title, str):
            continue
        try:
            observation = TitleObservation(
                title, _updated_ns(entry.get("updated_at")), ordinal, source
            )
        except SessionIdError:
            continue
        if latest is None or observation.order > latest.order:
            latest = observation
    return latest
