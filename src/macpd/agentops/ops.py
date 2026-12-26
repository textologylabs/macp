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
from macpd.guides import NativeReply, PlanError, check_plan_fields, validate_plan
from macpd.store.kernel import Object
from macpd.store.wire import MAX_BODY, MAX_PAGE, encode

_GUIDE_TEXT_LIMIT = 32768
_FOLDER = (
    "is a folder. A source must be a file. For a walkthrough of folders, use plan.source "
    '{"request": true}, no sources, and one plain-text step per folder.'
)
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


def _outside(where: str) -> OperationError:
    return OperationError(
        "source_outside_folder", f"{where}.path is outside the session folder or unreadable."
    )


def _source_parts(path: Path, root: Path, configured: Path, where: str) -> tuple[str, ...]:
    if not path.is_absolute():
        return path.parts
    for allowed in (root, configured):
        if path.is_relative_to(allowed):
            return path.relative_to(allowed).parts
    raise _outside(where)


def _open_file(path: Path, root: Path, configured: Path, where: str) -> bytes:
    """Open beneath the authorised folder without resolving an escaping link target."""

    pending = deque(_source_parts(path, root, configured, where))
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
                    raise _outside(where)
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
                    raise _outside(where) from None
                if target.is_absolute():
                    directories = directories[:1]
                pending.extendleft(reversed(_source_parts(target, root, configured, where)))
                continue
            cleanup.callback(os.close, descriptor)
            if pending:
                directories.append(descriptor)
                continue
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode):
                raise PlanError(f"{where}.path {_FOLDER}")
            if not stat.S_ISREG(info.st_mode):
                raise PlanError(f"{where}.path is not a regular file.")
            if info.st_size > MAX_PAGE:
                raise PlanError(f"{where}.path is larger than {MAX_PAGE} bytes.")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return stream.read(MAX_PAGE + 1)
    # No component left to open: the path names the session folder itself.
    raise PlanError(f"{where}.path {_FOLDER}")


def _read_source(path: str, folder: str, where: str) -> str:
    try:
        configured = Path(folder).absolute()
        root = configured.resolve(strict=True)  # Only the trusted session folder.
        raw = _open_file(Path(path), root, configured, where)
        if len(raw) > MAX_PAGE:
            raise PlanError(f"{where}.path is larger than {MAX_PAGE} bytes.")
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PlanError(f"{where}.path is not UTF-8 text.") from None
    except FileNotFoundError:
        raise PlanError(f"{where}.path does not exist in the session folder.") from None
    except (OSError, RuntimeError):
        raise _outside(where) from None


def _checked_excerpts(value: object, folder: str) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        raise PlanError("sources must be a list of 1 to 32 {path, excerpt} objects, or left out.")
    content: dict[str, str] = {}
    excerpts: dict[str, list[str]] = {}
    for index, source in enumerate(value):
        where = f"sources[{index}]"
        if not isinstance(source, dict) or source.keys() != {"path", "excerpt"}:
            raise PlanError(f"{where} must have exactly path and excerpt.")
        path, excerpt = source["path"], source["excerpt"]
        if (
            not isinstance(path, str)
            or not 1 <= len(path) <= 4096
            or not path.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
        ):
            raise PlanError(f"{where}.path must be a file path without control characters.")
        if (
            not isinstance(excerpt, str)
            or not excerpt.strip()
            or len(excerpt) > _GUIDE_TEXT_LIMIT
            or "\0" in excerpt
        ):
            raise PlanError(
                f"{where}.excerpt must be nonempty text of at most {_GUIDE_TEXT_LIMIT} characters."
            )
        if path not in content:
            content[path] = _read_source(path, folder, where)
        file_text = content[path]
        offset = file_text.find(excerpt)
        options = excerpts.setdefault(path, [])
        if excerpt in options:
            raise PlanError(f"{where} repeats an earlier excerpt of the same file.")
        if offset < 0 or file_text.find(excerpt, offset + 1) >= 0:
            raise PlanError(
                f"{where}.excerpt must be copied exactly from the file and appear there once."
            )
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
        raise OperationError(
            "invalid_plan", "A reply to a guide step cannot start a guide. Answer in plain text."
        )
    try:
        if not isinstance(plan, dict):
            raise PlanError("plan must be a JSON object.")
        check_plan_fields(plan)
        if plan["kind"] != "start":
            raise PlanError('plan.kind must be "start".')
        if source_payload is not None and (
            kind not in ("drill", "walkthrough") or plan["mode"] != kind
        ):
            raise PlanError('plan.mode must be the same as kind: "walkthrough" or "drill".')
        files = (
            _checked_excerpts(source_payload["sources"], folder)
            if source_payload is not None and "sources" in source_payload
            else None
        )
        return validate_plan(plan, request=request, guide_endpoint_id=endpoint, files=files)
    except PlanError as error:
        raise OperationError("invalid_plan", str(error)) from None
    except (ValueError, UnicodeError, RecursionError):
        raise OperationError("invalid_plan", "The plan could not be read.") from None
