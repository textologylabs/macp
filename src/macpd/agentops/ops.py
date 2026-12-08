"""Input and guide-source validation for the version 1 operations."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections import deque
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path

from macpd.agentops import AgentOperation, OperationError
from macpd.guides import NativeReply, validate_plan
from macpd.store.kernel import Object
from macpd.store.wire import MAX_BODY, MAX_PAGE, encode

_GUIDE_TEXT_LIMIT = 32768
_OPERATIONS = {
    "answer": ("manager", {"text"}, {"guide"}),
    "start_guide": ("mcp", {"kind", "plan"}, {"sources"}),
}


def binding_for(operation: AgentOperation) -> str:
    if operation not in _OPERATIONS:
        raise OperationError("wrong_operation")
    return _OPERATIONS[operation][0]


def operation_digest(operation: AgentOperation, payload: Mapping[str, object]) -> str:
    _, required, optional = _OPERATIONS[operation]
    if not isinstance(payload, dict) or not required <= payload.keys() <= required | optional:
        raise OperationError("invalid_payload")
    try:
        canonical = encode([operation, payload], sort_keys=True)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise OperationError("invalid_payload") from None
    if len(canonical) > MAX_BODY:
        raise OperationError("invalid_payload")
    return hashlib.sha256(canonical).hexdigest()


def answer_text(payload: Object) -> str:
    text = payload["text"]
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > _GUIDE_TEXT_LIMIT
        or "\0" in text
    ):
        raise OperationError("invalid_payload")
    return text


def _source_parts(path: Path, root: Path, configured: Path) -> tuple[str, ...]:
    if not path.is_absolute():
        return path.parts
    for allowed in (root, configured):
        if path.is_relative_to(allowed):
            return path.relative_to(allowed).parts
    raise OperationError("source_outside_folder")


def _open_file(path: Path, root: Path, configured: Path) -> bytes:
    """Open beneath the authorised folder without resolving an escaping link target."""

    pending = deque(_source_parts(path, root, configured))
    directory_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as cleanup:
        directory = os.open(root.anchor, directory_flags)
        cleanup.callback(os.close, directory)
        for component in root.parts[1:]:
            directory = os.open(component, directory_flags, dir_fd=directory)
            cleanup.callback(os.close, directory)
        directories = [directory]
        links = 0
        while pending:
            part = pending.popleft()
            if part == "..":
                if len(directories) == 1:
                    raise OperationError("source_outside_folder")
                directories.pop()
                continue
            parent = directories[-1]
            try:
                descriptor = os.open(
                    part, directory_flags if pending else file_flags, dir_fd=parent
                )
            except OSError as error:
                if error.errno not in {errno.ELOOP, errno.ENOTDIR}:
                    raise
                # readlink observes the link itself, without touching any destination.
                target = Path(os.readlink(part, dir_fd=parent))
                links += 1
                if links > 40:
                    raise OperationError("source_outside_folder") from None
                if target.is_absolute():
                    directories = directories[:1]
                pending.extendleft(reversed(_source_parts(target, root, configured)))
                continue
            cleanup.callback(os.close, descriptor)
            if pending:
                directories.append(descriptor)
                continue
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PAGE:
                raise ValueError("Guide source must be a bounded regular file")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return stream.read(MAX_PAGE + 1)
    raise ValueError("Expected a file beneath the session folder")


def _read_source(path: str, folder: str) -> str:
    try:
        configured = Path(folder).absolute()
        root = configured.resolve(strict=True)  # Only the trusted session folder.
        raw = _open_file(Path(path), root, configured)
        if len(raw) > MAX_PAGE:
            raise ValueError("Guide source exceeds the file limit")
        return raw.decode("utf-8")
    except FileNotFoundError:
        raise ValueError("Guide source is unavailable") from None
    except (OSError, RuntimeError):
        raise OperationError("source_outside_folder") from None


def _checked_excerpts(value: object, folder: str) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        raise ValueError("Invalid guide source list")
    content: dict[str, str] = {}
    excerpts: dict[str, list[str]] = {}
    for source in value:
        if not isinstance(source, dict) or source.keys() != {"path", "excerpt"}:
            raise ValueError("Invalid guide source")
        path, excerpt = source["path"], source["excerpt"]
        if (
            not isinstance(path, str)
            or not 1 <= len(path) <= 4096
            or not path.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or not isinstance(excerpt, str)
            or not excerpt.strip()
            or len(excerpt) > _GUIDE_TEXT_LIMIT
            or "\0" in excerpt
        ):
            raise ValueError("Invalid guide file or excerpt")
        if path not in content:
            content[path] = _read_source(path, folder)
        file_text = content[path]
        offset = file_text.find(excerpt)
        options = excerpts.setdefault(path, [])
        if offset < 0 or file_text.find(excerpt, offset + 1) >= 0 or excerpt in options:
            raise ValueError("Guide excerpt must match a unique passage of the file")
        options.append(excerpt)
    return {path: tuple(items) for path, items in excerpts.items()}


def checked_guide(
    plan: object,
    *,
    request: Object,
    endpoint: str,
    kind: object = None,
    source_payload: Object | None = None,
    folder: str = "",
) -> NativeReply:
    if request.get("stepContext") or request.get("sourceAnchor"):
        raise OperationError("invalid_plan")
    try:
        if not isinstance(plan, dict) or plan.get("kind") != "start":
            raise ValueError("Invalid addressed guide plan")
        if source_payload is not None and (
            kind not in ("drill", "walkthrough") or plan.get("mode") != kind
        ):
            raise ValueError("Guide kind does not match plan")
        files = (
            _checked_excerpts(source_payload["sources"], folder)
            if source_payload is not None and "sources" in source_payload
            else None
        )
        return validate_plan(plan, request=request, guide_endpoint_id=endpoint, files=files)
    except (ValueError, UnicodeError, RecursionError):
        raise OperationError("invalid_plan") from None
