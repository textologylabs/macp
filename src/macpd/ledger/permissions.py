"""Classify permission evidence before deriving session-scoped rules."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from typing import Any

Object = dict[str, Any]

PROTECTED = frozenset(
    {
        ".git",
        ".mcp.json",
        ".bashrc",
        ".bash_profile",
        ".bash_login",
        ".bash_logout",
        ".profile",
        ".zshenv",
        ".zprofile",
        ".zshrc",
        ".zlogin",
        ".zlogout",
        ".zsh",
        ".cshrc",
        ".tcshrc",
        ".login",
        ".logout",
        ".kshrc",
        ".mkshrc",
        "profile.d",
        "config.fish",
        "fish_variables",
        "bashrc",
        "bash.bashrc",
        "zshenv",
        "zprofile",
        "zshrc",
        "zlogin",
    }
)
EDIT_INPUTS = {
    "Write": frozenset(("file_path", "content")),
    "Edit": frozenset(("file_path", "old_string", "new_string", "replace_all")),
}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _protected(relative: Path) -> bool:
    parts = tuple(part.casefold() for part in relative.parts)
    return any(part in PROTECTED for part in parts) or ("fish" in parts and "conf.d" in parts)


def _safe_edit_target(root: Path, lexical: Path) -> bool:
    relative = lexical.relative_to(root)
    if not relative.parts or ".." in relative.parts or _protected(root):
        return False

    parts = deque(relative.parts)
    current = root
    links = 0
    while parts:
        part = parts.popleft()
        if part == "..":
            if current == root or not current.is_dir():
                return False
            current = current.parent
            continue

        candidate = current / part
        inside = candidate.relative_to(root)
        # Inside the project every dot path is protected: agent tools keep their project
        # settings, hooks and rules in dot folders the core cannot name.
        if _protected(inside) or any(name.startswith(".") for name in inside.parts):
            return False
        try:
            status = candidate.lstat()
        except FileNotFoundError:
            status = None

        if status is not None and S_ISLNK(status.st_mode):
            links += 1
            if links > 40:
                return False
            target = candidate.readlink()
            if target.is_absolute():
                target = target.relative_to(root)
                current = root
            parts.extendleft(reversed(target.parts))
            continue

        current = candidate
        if not parts:
            return status is None or S_ISREG(status.st_mode) and status.st_nlink == 1

    return False


def classify(
    folder: str,
    tool: str,
    action: str,
    detail: Object,
    tool_input: Object | None = None,
) -> tuple[Object, Object | None]:
    # Only an exact, understood native input can acquire the edit rule. A display
    # path alone cannot prove that an edit operation has a single target.
    rule = None
    display = {
        key: value
        for key, value in detail.items()
        if key in {"cwd", "command", "path"} and _text(value)
    }
    try:
        root = Path(folder).resolve(strict=True)
        if not root.is_dir():
            return {"action": {"kind": "other"}, "detail": display}, None
        if action == "command" and tool == "Bash" and set(detail) <= {"command", "cwd"}:
            command, cwd = detail.get("command"), detail.get("cwd", folder)
            if _text(command) and _text(cwd) and Path(cwd).is_absolute():
                resolved_cwd = Path(cwd).resolve(strict=True)
                if resolved_cwd.is_dir() and (
                    tool_input is None
                    or set(tool_input) <= {"command", "cwd"}
                    and tool_input.get("command") == command
                    and tool_input.get("cwd", cwd) == cwd
                ):
                    rule = {"kind": "command", "command": command, "cwd": str(resolved_cwd)}
        if (
            action == "edit"
            and tool in EDIT_INPUTS
            and tool_input is not None
            and set(tool_input) <= EDIT_INPUTS[tool]
            and set(detail) <= {"path", "cwd"}
            and _text(detail.get("path"))
            and detail["path"] == tool_input.get("file_path")
        ):
            cwd = Path(detail.get("cwd", folder))
            target = Path(detail["path"])
            lexical = target if target.is_absolute() else cwd / target
            if _safe_edit_target(root, lexical):
                rule = {"kind": "edit", "folder": str(root)}
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return {"action": {"kind": rule["kind"] if rule else "other"}, "detail": display}, rule
