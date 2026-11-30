"""Read exact Kiro CLI V2 conversations from the native JSON session store."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, TypeGuard

from .native_sessions import (
    MAX_NEW_BYTES,
    MAX_REPLY_BYTES,
    Candidate,
    TranscriptWindowExpired,
    _entries,
    _object,
    _rows,
    _uuid,
    native_file,
)

_VERSION = "Kiro CLI V2"


def _session_id(value: Any) -> TypeGuard[str]:
    return _uuid(value) and value != "00000000-0000-0000-0000-000000000000"


def _root(home: Path) -> Path:
    override = os.environ.get("KIRO_HOME")
    if override is None:
        return home / ".kiro"
    root = Path(override)
    if not root.is_absolute():
        raise PermissionError("Unsafe Kiro configuration directory")
    info = root.lstat()
    if (
        root.resolve(strict=True) != root
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise PermissionError("Unsafe Kiro configuration directory")
    return root


@contextmanager
def _private_file(path: Path) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    with native_file(path) as file:
        info = os.fstat(file.fileno())
        if info.st_mode & 0o077:
            raise PermissionError("Kiro conversation file is not private")
        yield file, info


def _metadata(path: Path, session_id: str) -> tuple[str, dict[str, Any]]:
    with _private_file(path.with_suffix(".json")) as (file, info):
        if info.st_size > MAX_NEW_BYTES:
            raise TranscriptWindowExpired("Kiro metadata exceeds the collection window")
        try:
            meta = _object(json.loads(file.read(MAX_NEW_BYTES + 1)))
        except (ValueError, RecursionError):
            raise ValueError("Malformed Kiro session metadata") from None
    state = _object(meta.get("session_state"))
    workspace = meta.get("cwd")
    if not (
        meta.get("session_id") == session_id
        and _object(state.get("rts_model_state")).get("conversation_id") == session_id
        and state.get("version") == "v1"
        and isinstance(workspace, str)
        and 0 < len(workspace) <= 4096
        and workspace.startswith("/")
        and all(letter.isprintable() for letter in workspace)
        and str(Path(workspace)) == workspace
        and ".." not in Path(workspace).parts
    ):
        raise ValueError("Kiro metadata could not be attributed to the selected session")
    return workspace, _object(state.get("conversation_metadata"))


def discover(home: Path) -> list[Candidate]:
    """Discover saved local conversations without reading their message logs."""
    try:
        directory = _root(home) / "sessions" / "cli"
    except (OSError, RuntimeError, ValueError):
        return []
    found: list[Candidate] = []
    for path in _entries(directory, directories=False, cap=100):
        if path.suffix != ".jsonl" or not _session_id(path.stem):
            continue
        try:
            with _private_file(path) as (_, info):
                workspace, _ = _metadata(path, path.stem)
        except (OSError, ValueError):
            continue
        found.append(
            Candidate(
                "kiro",
                path.stem,
                "Kiro conversation",
                workspace,
                _VERSION,
                str(path),
                info.st_dev,
                info.st_ino,
            )
        )
        if len(found) == 20:
            break
    return found


@contextmanager
def _selected(candidate: Candidate) -> Iterator[tuple[BinaryIO, int, dict[str, Any]]]:
    path = Path(candidate.path)
    if not _session_id(candidate.session_id) or path.name != candidate.session_id + ".jsonl":
        raise ValueError("Invalid Kiro session identity")
    with _private_file(path) as (file, info):
        if (info.st_dev, info.st_ino) != (candidate.device, candidate.inode):
            raise PermissionError("The selected Kiro session log was replaced")
        workspace, conversation = _metadata(path, candidate.session_id)
        if workspace != candidate.workspace:
            raise ValueError("The selected Kiro workspace changed")
        yield file, info.st_size, conversation


def boundary(candidate: Candidate) -> int:
    """Return the byte boundary before a new request is sent."""
    with _selected(candidate) as (_, size, _):
        return size


def _completed_replies(conversation: dict[str, Any]) -> dict[str, str]:
    turns = conversation.get("user_turn_metadatas")
    if not isinstance(turns, list):
        return {}
    replies: dict[str, str] = {}
    for turn in map(_object, turns):
        ids = turn.get("message_ids")
        if (
            turn.get("end_reason") == "UserTurnEnd"
            and set(_object(turn.get("result"))) == {"Ok"}
            and isinstance(ids, list)
            and len(ids) >= 2
            and _session_id(ids[0])
            and _session_id(ids[-1])
            and ids[0] != ids[-1]
        ):
            replies[ids[0]] = ids[-1] if ids[0] not in replies else ""
    return replies


def _message(row: dict[str, Any]) -> tuple[str, str]:
    data = _object(row.get("data"))
    ident, blocks = data.get("message_id"), data.get("content")
    if row.get("version") != "v1" or not _session_id(ident) or not isinstance(blocks, list):
        return "", ""
    text: list[str] = []
    for item in map(_object, blocks):
        item_text = item.get("data")
        if item.get("kind") != "text" or not isinstance(item_text, str):
            return ident, ""
        text.append(item_text)
    return ident, "".join(text)


def response(candidate: Candidate, offset: int, prompt: str, marker: str) -> str | None:
    return response_matching(candidate, offset, lambda observed: observed == prompt, marker)


def response_matching(
    candidate: Candidate,
    offset: int,
    matches: Callable[[str], bool],
    marker: str,
) -> str | None:
    """Collect a fresh reply linked to the exact prompt by the saved turn metadata."""
    with _selected(candidate) as (file, size, conversation):
        if not 0 <= offset <= size:
            raise ValueError("The selected Kiro session log was truncated")
        if size - offset > MAX_NEW_BYTES:
            raise TranscriptWindowExpired("Kiro reply exceeds the collection window")
        if offset:
            file.seek(offset - 1)
            if file.read(1) != b"\n":
                return None
        replies = _completed_replies(conversation)
        expected = ""
        answer: str | None = None
        matched_prompt = False
        for row in _rows(file, size, start=offset):
            ident, content = _message(row)
            if row.get("kind") == "Prompt":
                expected = ""
                if matches(content):
                    if matched_prompt:
                        return None
                    matched_prompt = True
                    expected = replies.get(ident, "")
            elif row.get("kind") == "AssistantMessage" and expected and ident == expected:
                if answer is not None:
                    return None
                answer = content.strip()
        if not answer:
            return None
        try:
            if len(answer.encode("utf-8")) > MAX_REPLY_BYTES:
                return None
        except UnicodeEncodeError:
            return None
        return answer if answer == marker or answer.startswith(marker + "\n") else None


def stream_response(output: bytes, session_id: str) -> str | None:
    """Verify the plain-text result from one exact V2 stream-json invocation."""
    if not _session_id(session_id) or len(output) > MAX_NEW_BYTES:
        return None
    try:
        events = [_object(json.loads(line)) for line in output.splitlines() if line.strip()]
    except (ValueError, RecursionError):
        return None
    if len(events) < 3:
        return None
    start, *updates, finish = events
    header, footer = _object(start.get("data")), _object(finish.get("data"))
    answer = footer.get("finalText")
    if not (
        start.get("type") == "runStarted"
        and header.get("engine") == "v2"
        and header.get("payloadSchema") == "acp"
        and finish.get("type") == "runFinished"
        and footer.get("sessionId") == session_id
        and footer.get("status") == "success"
        and footer.get("stopReason") == "end_turn"
        and footer.get("finalTextTruncated") is False
        and isinstance(answer, str)
        and answer.strip()
    ):
        return None
    chunks: list[str] = []
    for event in updates:
        data = _object(event.get("data"))
        if data.get("sessionId") != session_id:
            return None
        if event.get("type") == "metadata":
            continue
        update = _object(data.get("update"))
        content = _object(update.get("content"))
        if not (
            event.get("type") == "sessionUpdate"
            and update.get("sessionUpdate") in ("agent_message_chunk", "agent_thought_chunk")
            and content.get("type") == "text"
            and isinstance(content.get("text"), str)
        ):
            return None
        if update.get("sessionUpdate") == "agent_message_chunk":
            chunks.append(content["text"])
    try:
        if len(answer.encode("utf-8")) > MAX_REPLY_BYTES:
            return None
    except UnicodeEncodeError:
        return None
    return answer if answer == "".join(chunks) else None
