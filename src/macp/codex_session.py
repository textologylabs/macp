"""Discover the calling Codex thread from local metadata."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

_MISSING_TIME = datetime.min.replace(tzinfo=timezone.utc)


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
                except ValueError:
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


def detect(title_override: str | None = None) -> tuple[str, str]:
    """Return the title and opaque identity of the exact local Codex thread."""
    identity = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")
    if identity is None or not _usable(identity) or len(identity) > 256:
        raise SessionError("Codex has no usable local thread ID; pass --host-session explicitly")
    if title_override is not None:
        if not _usable(title_override):
            raise SessionError("Codex title must be a nonempty single line")
        return title_override, identity

    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    title = _latest_title(home / "session_index.jsonl", identity)
    if title is None:
        raise SessionError("Codex has no title for this thread in its local index; pass --title")
    return title, identity
