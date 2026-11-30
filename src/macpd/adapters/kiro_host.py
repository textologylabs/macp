"""Read exact Kiro CLI V2 conversations from its local macOS store."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from .native_sessions import (
    MAX_NEW_BYTES,
    MAX_REPLY_BYTES,
    Candidate,
    TranscriptWindowExpired,
    _object,
    _uuid,
    native_file,
)

_STORE = Path("Library/Application Support/kiro-cli/data.sqlite3")
_VERSION = "Kiro CLI V2"
_MAX_DISCOVERY_ROWS = 100
_MAX_HISTORY = 10_000


@contextmanager
def _store(
    path: Path, candidate: Candidate | None = None
) -> Iterator[tuple[sqlite3.Connection, os.stat_result]]:
    # Check the parent chain and regular-file ownership, as for other hosts.
    # SQLite opens by path, so confirm that the path still points to the same file.
    with native_file(path) as file:
        info = os.fstat(file.fileno())
        if info.st_mode & 0o077 or (
            candidate and (info.st_dev, info.st_ino) != (candidate.device, candidate.inode)
        ):
            raise PermissionError("The selected Kiro store is unsafe or was replaced")
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                current = path.lstat()
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise PermissionError("The selected Kiro store was replaced")
                db.set_progress_handler(lambda: 1, 1_000_000)
                db.execute("PRAGMA query_only = ON")
                db.execute("PRAGMA trusted_schema = OFF")
                table = db.execute(
                    "SELECT type FROM sqlite_master WHERE name = 'conversations_v2'"
                ).fetchone()
                if table != ("table",):
                    raise ValueError("Unsupported Kiro conversation store")
                yield db, info
        except sqlite3.Error:
            raise OSError("Cannot read the selected Kiro conversation store") from None


def _session_id(value: Any) -> bool:
    return _uuid(value) and value != "00000000-0000-0000-0000-000000000000"


def discover(home: Path) -> list[Candidate]:
    """Discover local V2 conversations using only workspace and identity metadata."""
    path = home / _STORE
    try:
        with _store(path) as (db, info):
            rows = db.execute(
                """
                SELECT key, conversation_id,
                       CASE WHEN length(CAST(value AS BLOB)) <= ? AND json_valid(value)
                            THEN json_extract(value, '$.conversation_id') END,
                       CASE WHEN length(CAST(value AS BLOB)) <= ? AND json_valid(value)
                            THEN json_type(value, '$.history') END
                FROM conversations_v2
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (MAX_NEW_BYTES, MAX_NEW_BYTES, _MAX_DISCOVERY_ROWS),
            )
            found: dict[str, Candidate | None] = {}
            for workspace, session_id, embedded_id, history_type in rows:
                if not _session_id(session_id):
                    continue
                if session_id in found or not (
                    embedded_id == session_id
                    and history_type == "array"
                    and isinstance(workspace, str)
                    and 0 < len(workspace) <= 4096
                    and workspace.startswith("/")
                    and all(letter.isprintable() for letter in workspace)
                    and str(Path(workspace)) == workspace
                    and ".." not in Path(workspace).parts
                ):
                    found[session_id] = None
                    continue
                found[session_id] = Candidate(
                    "kiro",
                    session_id,
                    "Kiro conversation",
                    workspace,
                    _VERSION,
                    str(path),
                    info.st_dev,
                    info.st_ino,
                )
            return [candidate for candidate in found.values() if candidate][:20]
    except (OSError, ValueError):
        return []


def _history(candidate: Candidate) -> list[Any]:
    if not _session_id(candidate.session_id):
        raise ValueError("Invalid Kiro session identity")
    with _store(Path(candidate.path), candidate) as (db, _):
        row = db.execute(
            """
            SELECT CASE WHEN length(CAST(value AS BLOB)) <= ? THEN value END
            FROM conversations_v2 WHERE key = ? AND conversation_id = ?
            """,
            (MAX_NEW_BYTES, candidate.workspace, candidate.session_id),
        ).fetchone()
    if row is None:
        raise ValueError("The selected Kiro conversation is missing")
    if row[0] is None:
        raise TranscriptWindowExpired("The selected Kiro history exceeds the collection window")
    try:
        value = _object(json.loads(row[0]))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("The selected Kiro conversation is malformed") from None
    history = value.get("history")
    if value.get("conversation_id") != candidate.session_id or not isinstance(history, list):
        raise ValueError("The selected Kiro conversation could not be attributed")
    if len(history) > _MAX_HISTORY:
        raise TranscriptWindowExpired("The selected Kiro history exceeds the collection window")
    return history


def boundary(candidate: Candidate) -> int:
    """Return the number of completed history records present before delivery."""
    return len(_history(candidate))


def response(candidate: Candidate, offset: int, prompt: str, marker: str) -> str | None:
    """Collect a fresh exact-prompt answer from Kiro's saved history."""
    history = _history(candidate)
    if not 0 <= offset <= len(history):
        raise ValueError("The selected Kiro history was truncated")
    answer: str | None = None
    for item in history[offset:]:
        turn = _object(item)
        user = _object(_object(_object(turn.get("user")).get("content")).get("Prompt"))
        if user.get("prompt") != prompt:
            continue
        assistant = _object(_object(turn.get("assistant")).get("Response"))
        text, message_id = assistant.get("content"), assistant.get("message_id")
        if answer is not None or not (
            isinstance(text, str) and isinstance(message_id, str) and message_id.strip()
        ):
            return None
        answer = text.strip()
        if len(answer.encode("utf-8")) > MAX_REPLY_BYTES or not (
            answer == marker or answer.startswith(marker + "\n")
        ):
            return None
    return answer
