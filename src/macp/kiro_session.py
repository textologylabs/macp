"""Read the per-chat identity supplied by a local Kiro CLI caller."""

from __future__ import annotations

import ctypes
import json
import os
import pwd
import re
import selectors
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import BinaryIO

from macp.host import _BSD_INFO, _PROC_PIDTBSDINFO, _libproc
from macp.session_ids import HostBinding

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_START_EVENTS = ("SessionStart", "AgentSpawn", "agentSpawn")
_PUBLIC_EXECUTABLE = "kiro-cli"
_HOOK_EXECUTABLE = "kiro-cli-chat"
_SYSTEM_BIN_DIRS = (Path("/usr/local/bin"), Path("/opt/homebrew/bin"), Path("/usr/bin"))
_EVENT_LIMIT = 16 * 1024
_LIST_LIMIT = 1024 * 1024
_LIST_TIMEOUT = 8
_QUERY_SANDBOX = (
    "(version 1)(allow default)(deny network*)(deny file-write*)"
    '(allow file-write* (literal "/dev/null"))'
)


class SessionError(Exception):
    """The calling Kiro conversation could not be verified."""


def _parent_process(pid: int) -> tuple[int, int, Path]:
    """Read a parent PID, effective UID, and executable without reading command arguments."""
    if sys.platform == "darwin":
        library = _libproc()
        info = ctypes.create_string_buffer(_BSD_INFO.size)
        if library.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, info, len(info)) != len(info):
            raise OSError("process information is unavailable")
        _, _, _, actual_pid, parent, uid, *_ = _BSD_INFO.unpack(info)
        executable = ctypes.create_string_buffer(4096)
        if actual_pid != pid or library.proc_pidpath(pid, executable, len(executable)) <= 0:
            raise OSError("process executable is unavailable")
        return parent, uid, Path(os.fsdecode(executable.value))
    if sys.platform == "linux":
        directory = os.open(f"/proc/{pid}", os.O_RDONLY | os.O_DIRECTORY)
        try:
            with os.fdopen(os.open("status", os.O_RDONLY, dir_fd=directory), "rb") as status:
                fields = dict(line.split(b":", 1) for line in status if b":" in line)
            parent = int(fields[b"PPid"])
            uid = int(fields[b"Uid"].split()[1])
            return parent, uid, Path(os.readlink("exe", dir_fd=directory))
        finally:
            os.close(directory)
    raise OSError("the platform does not expose supported process information")


def _executable_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK):
        return info.st_dev, info.st_ino
    return None


def _installed_public_executables(uid: int) -> dict[tuple[int, int], Path]:
    directories = list(_SYSTEM_BIN_DIRS)
    try:
        home = Path(pwd.getpwuid(uid).pw_dir)
    except (KeyError, OSError):
        pass
    else:
        if home.is_absolute():
            directories.insert(0, home / ".local" / "bin")

    installed: dict[tuple[int, int], Path] = {}
    for directory in directories:
        path = directory / _PUBLIC_EXECUTABLE
        identity = _executable_identity(path)
        if identity is not None:
            installed.setdefault(identity, path)
    return installed


def _cli_ancestor(*, public_only: bool = False) -> Path | None:
    """Recognize the terminal CLI surface without using process identity as chat identity."""
    effective_uid = os.geteuid()
    installed = None
    pid = os.getppid()
    try:
        for _ in range(8):
            if pid <= 1:
                break
            pid, uid, executable = _parent_process(pid)
            if uid != effective_uid:
                break
            if not executable.is_absolute():
                continue
            if executable.name == _HOOK_EXECUTABLE:
                if not public_only:
                    return executable
                continue
            if installed is None:
                installed = _installed_public_executables(effective_uid)
            identity = _executable_identity(executable)
            if identity is not None and identity in installed:
                # The kernel may report a versioned hardlink to the public path.
                return installed[identity]
    except (OSError, ValueError, KeyError, IndexError):
        pass
    return None


def _session_id(value: object) -> str:
    if isinstance(value, str):
        identity = value.removeprefix("sess_")
        if _UUID.fullmatch(identity):
            return identity
    raise SessionError("Kiro requires a canonical per-chat UUID")


def _hook_session(source: BinaryIO) -> str:
    try:
        data = source.read(_EVENT_LIMIT + 1)
        if not data or len(data) > _EVENT_LIMIT:
            raise ValueError
        event = json.loads(data)
    except (OSError, ValueError, RecursionError):
        raise SessionError("invalid Kiro session-start payload") from None
    if not isinstance(event, dict) or event.get("hook_event_name") not in _START_EVENTS:
        raise SessionError("expected a Kiro SessionStart hook event")
    return _session_id(event.get("session_id"))


_LISTING_ENVIRONMENT = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "KIRO_HOME")


def _listing_environment() -> dict[str, str]:
    """Drop the chat's own Kiro variables: with them the CLI lists no local sessions."""
    return {name: os.environ[name] for name in _LISTING_ENVIRONMENT if name in os.environ}


def _session_listing(executable: Path, cwd: str) -> bytes:
    """Run the workspace's native CLI listing with network and file writes disabled."""
    if sys.platform != "darwin":
        raise SessionError("read-only Kiro CLI session lookup is unavailable on this platform")
    try:
        override = os.environ.get("KIRO_HOME")
        if override is not None:
            home = Path(override)
            if not home.is_absolute() or home.resolve(strict=True) != home or not home.is_dir():
                raise SessionError("KIRO_HOME must be an absolute, non-symlinked directory")
        deadline = time.monotonic() + _LIST_TIMEOUT
        with subprocess.Popen(
            [
                "/usr/bin/sandbox-exec",
                "-p",
                _QUERY_SANDBOX,
                os.fspath(executable),
                "chat",
                "--v3",
                "--list-sessions",
                "--format",
                "json",
            ],
            cwd=cwd,
            env=_listing_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            assert process.stdout is not None
            data = bytearray()
            try:
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    while len(data) <= _LIST_LIMIT:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not ready.select(remaining):
                            raise TimeoutError
                        chunk = os.read(
                            process.stdout.fileno(), min(65536, _LIST_LIMIT + 1 - len(data))
                        )
                        if not chunk:
                            break
                        data.extend(chunk)
                if len(data) > _LIST_LIMIT or process.wait(
                    timeout=max(0.0, deadline - time.monotonic())
                ):
                    raise ValueError
            finally:
                if process.poll() is None:
                    process.kill()
                process.stdout.close()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise SessionError("read-only Kiro CLI session lookup failed") from None
    return bytes(data)


def _listed_session(data: bytes, cwd: str, identity: str) -> bool:
    try:
        listing = json.loads(data)
    except (ValueError, RecursionError):
        return False
    if not isinstance(listing, list) or len(listing) != 1:
        return False
    scope = listing[0]
    if (
        not isinstance(scope, dict)
        or scope.get("cwd") != cwd
        or scope.get("complete") is not True
        or not isinstance(sessions := scope.get("sessions"), list)
    ):
        return False
    matches = [
        record
        for record in sessions
        if isinstance(record, dict) and record.get("sessionId") == f"sess_{identity}"
    ]
    return (
        len(matches) == 1
        and matches[0].get("source") == "v3"
        and matches[0].get("executionTarget") == "local"
    )


def calling_binding(
    *, session_start: BinaryIO | None = None, host_session: str | None = None
) -> HostBinding:
    """Read a dedicated CLI hook event or check an explicitly supplied chat UUID."""
    if session_start is not None:
        if host_session is not None:
            raise SessionError("Kiro session-start input and a host session are mutually exclusive")
        if not _cli_ancestor():
            raise SessionError("Kiro session-start requires a local terminal CLI caller")
        return HostBinding("kiro", "kiro", _hook_session(session_start))

    if host_session is not None:
        identity = _session_id(host_session)
        executable = _cli_ancestor(public_only=True)
        if executable is None:
            raise SessionError("explicit Kiro lookup requires the public kiro-cli terminal caller")
        try:
            cwd = os.getcwd()
        except OSError:
            raise SessionError("Kiro CLI workspace is unavailable") from None
        if not _listed_session(_session_listing(executable, cwd), cwd, identity):
            raise SessionError("no unique local V3 Kiro CLI session matches the supplied chat UUID")
        return HostBinding("kiro", "kiro", identity)

    # The Kiro Shell environment identifies the root, which may be shared by forks.
    raise SessionError("Kiro CLI does not expose a verifiable per-chat ID to this command")
