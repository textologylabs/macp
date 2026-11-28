"""Observe a Claude Code title within its verified native project scope."""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from macp.session_ids import (
    HostBinding,
    SessionIdError,
    TitleObservation,
    metadata_snapshot,
    native_source_fingerprint,
)

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class SessionError(Exception):
    """The calling Claude Code session could not be identified safely."""


def _canonical_uuid(value: str) -> str | None:
    try:
        identity = str(uuid.UUID(value))
    except ValueError:
        return None
    return identity if identity == value else None


def _locator(project: Path | None) -> str | None:
    configured = os.environ.get("CLAUDE_PROJECT_DIR")
    try:
        selected = Path(configured).expanduser() if configured else project
        if selected is None or not selected.is_absolute() or selected.is_symlink():
            return None
        canonical = selected.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not canonical.is_dir():
        return None
    return re.sub(r"[^a-zA-Z0-9]", "-", str(canonical))


@contextmanager
def _project_directory(locator: str) -> Iterator[int]:
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    with ExitStack() as stack:
        directory = os.open(home, _DIRECTORY)
        stack.callback(os.close, directory)
        projects = os.open("projects", _DIRECTORY, dir_fd=directory)
        stack.callback(os.close, projects)
        scope = os.open(locator, _DIRECTORY, dir_fd=projects)
        stack.callback(os.close, scope)
        yield scope


def calling_binding(project: Path | None = None) -> HostBinding:
    """Identify the calling UUID and retain an exact regular transcript's verified scope."""
    identity = _canonical_uuid(os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    if identity is None:
        raise SessionError("Claude Code has no usable local session UUID")
    locator = _locator(project)
    fingerprint = None
    if locator is not None:
        try:
            with _project_directory(locator) as directory:
                scope = native_source_fingerprint(directory, os.fstat(directory))
                if scope is not None:
                    info = os.stat(f"{identity}.jsonl", dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        fingerprint = scope
        except (OSError, RuntimeError):
            pass
    return HostBinding(
        "claude", "claude-code", identity, locator if fingerprint else None, fingerprint
    )


def observe_title(binding: HostBinding) -> TitleObservation | None:
    """Read the latest custom title from the exact bound transcript and nothing else."""
    if binding.provider != "claude-code" or binding.project is None or binding.scope is None:
        return None
    identity = _canonical_uuid(binding.host_id)
    if identity is None:
        return None
    try:
        with _project_directory(binding.project) as directory:
            if native_source_fingerprint(directory, os.fstat(directory)) != binding.scope:
                return None
            snapshot = metadata_snapshot(Path(f"{identity}.jsonl"), dir_fd=directory)
    except (OSError, RuntimeError):
        return None
    if snapshot is None:
        return None
    offset, data, source = snapshot
    latest: TitleObservation | None = None
    for line in data.splitlines(keepends=True):
        ordinal = offset
        offset += len(line)
        if b'"custom-title"' not in line or b'"customTitle"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (
            not isinstance(entry, dict)
            or entry.get("type") != "custom-title"
            or entry.get("sessionId") != identity
            or not isinstance(title := entry.get("customTitle"), str)
        ):
            continue
        try:
            # An untimed title entry's byte position stays fixed as other records append.
            latest = TitleObservation(title, 0, ordinal, source)
        except SessionIdError:
            continue
    return latest
