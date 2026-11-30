"""Explicit foreground delivery through a supported local host CLI."""

from __future__ import annotations

import json
import os
import pwd
import stat
import subprocess
from pathlib import Path
from uuid import UUID

_CLAUDE_VERSION = "2.1.263"
_CODEX_RELEASE = "0.172.0-aarch64-apple-darwin"
_TIMEOUT = 90
_MAX_PROMPT_BYTES = 256 * 1024
_MAX_RESULT_BYTES = 1024 * 1024


class DeliveryError(Exception):
    """A redacted delivery failure suitable for display to the caller."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _binary(host: str) -> Path | None:
    # Approved native installer layouts identify the tested versions without an
    # execution probe or trust in PATH or the selected workspace.
    home = _home()
    launcher = home / ".local" / "bin" / host
    if host == "claude":
        expected = home / ".local" / "share" / "claude" / "versions" / _CLAUDE_VERSION
    elif host == "codex":
        releases = home / ".codex" / "packages" / "standalone" / "releases"
        expected = releases / _CODEX_RELEASE / "bin" / "codex"
    else:
        return None
    try:
        trusted_owners = {0, os.getuid()}
        if launcher.resolve(strict=True) != expected or expected.resolve(strict=True) != expected:
            return None
        for directory in (*launcher.parents, *expected.parents):
            info = directory.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid not in trusted_owners
                or info.st_mode & 0o022
            ):
                return None
        info = expected.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid in trusted_owners
            and not info.st_mode & 0o022
            and os.access(expected, os.X_OK)
        ):
            return expected
    except (OSError, RuntimeError):
        pass
    return None


def delivery_mode(host: str) -> str:
    """Report whether the host has a supported local foreground resume route."""
    return "resume" if _binary(host) is not None else "manual"


def deliver(host: str, session_id: str, project: str | Path, prompt: str) -> None:
    """Run at most one resume attempt and require an exact successful native result."""
    binary = _binary(host)
    if binary is None:
        raise DeliveryError("host-manual-delivery")
    try:
        identifier = UUID(session_id)
        if not identifier.int or str(identifier) != session_id:
            raise ValueError
        workspace = Path(project)
        if not workspace.is_absolute() or workspace.resolve(strict=True) != workspace:
            raise ValueError
        if not workspace.is_dir():
            raise ValueError
        prompt_bytes = prompt.encode("utf-8")
        if not prompt_bytes.strip() or len(prompt_bytes) > _MAX_PROMPT_BYTES:
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise DeliveryError("host-invalid-delivery-input") from None

    try:
        result = subprocess.run(
            _command(host, binary, session_id),
            cwd=workspace,
            env={
                "HOME": str(_home()),
                "USER": pwd.getpwuid(os.getuid()).pw_name,
                "LOGNAME": pwd.getpwuid(os.getuid()).pw_name,
                "PATH": "/usr/bin:/bin",
                "LANG": "en_US.UTF-8",
            },
            input=prompt_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise DeliveryError("host-delivery-timeout") from None
    except OSError:
        raise DeliveryError("host-delivery-launch-failed") from None
    if result.returncode != 0:
        raise DeliveryError("host-delivery-exit-failed")
    validator = _claude_completed if host == "claude" else _codex_completed
    try:
        verified = len(result.stdout) <= _MAX_RESULT_BYTES and validator(result.stdout, session_id)
    except (ValueError, RecursionError):
        verified = False
    if not verified:
        raise DeliveryError("host-delivery-unverified")


def _command(host: str, binary: Path, session_id: str) -> list[str]:
    if host == "claude":
        return [
            str(binary),
            "--print",
            "--safe-mode",
            "--no-chrome",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--tools",
            "",
            "--permission-prompts",
            "none",
            "--output-format",
            "json",
            "--max-turns",
            "1",
            "--resume",
            session_id,
        ]
    argv = [
        str(binary),
        "-s",
        "read-only",
        "-a",
        "never",
        "exec",
        "resume",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--json",
    ]
    for feature in (
        "hooks",
        "shell_tool",
        "multi_agent",
        "multi_agent_v2",
        "shell_snapshot",
        "memories",
        "apps",
    ):
        argv.extend(("--disable", feature))
    return argv + [
        "-c",
        'web_search="disabled"',
        "-c",
        "project_doc_max_bytes=0",
        "-c",
        'model_reasoning_effort="low"',
        session_id,
        "-",
    ]


def _claude_completed(output: bytes, session_id: str) -> bool:
    completion = json.loads(output)
    return (
        isinstance(completion, dict)
        and completion.get("type") == "result"
        and completion.get("subtype") == "success"
        and completion.get("is_error") is False
        and type(completion.get("num_turns")) is int
        and completion["num_turns"] == 1
        and completion.get("session_id") == session_id
        and isinstance(completion.get("result"), str)
        and bool(completion["result"].strip())
    )


def _codex_completed(output: bytes, session_id: str) -> bool:
    records = [json.loads(line) for line in output.splitlines() if line.strip()]
    if len(records) < 4 or any(not isinstance(event, dict) for event in records):
        return False
    thread, start, *items, completion = records
    if (
        thread.get("type") != "thread.started"
        or thread.get("thread_id") != session_id
        or start.get("type") != "turn.started"
        or completion.get("type") != "turn.completed"
    ):
        return False
    replies = 0
    for event in items:
        kind, item = event.get("type"), event.get("item")
        if (
            kind not in {"item.started", "item.updated", "item.completed"}
            or not isinstance(item, dict)
            or item.get("type") not in {"reasoning", "agent_message"}
        ):
            return False
        if kind == "item.completed" and item["type"] == "agent_message":
            if not isinstance(item.get("text"), str) or not item["text"].strip():
                return False
            replies += 1
    return replies == 1
