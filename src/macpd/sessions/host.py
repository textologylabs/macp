"""Service-owned adapter host and its managed process handles."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import socket
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from weakref import WeakValueDictionary
from zipimport import zipimporter

import macpd
from macpd.agentops.credentials import SOCKET_ENV, TOKEN_ENV

from ._watchdog import POLL, open_lock, try_lock
from .adapter import AdapterError, StdioServer

_LOG = logging.getLogger(__name__)
_START_TIMEOUT = 10
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)*")
_TOKEN = re.compile(
    r"(?i)\bbearer\s+[^\s,;\"']+|macpd-agent-[\w-]+|"
    r"(?<![\w-])[A-Za-z0-9_-]{43}(?![\w-])"
)
_SECRET_FIELD = re.compile(r"(?i)token|secret|password|credential|authorization|api[-_ ]?key|email")
_BOOTSTRAP = """\
import runpy
import sys

sys.path.insert(0, sys.argv.pop(1))
runpy.run_module("macpd.sessions._watchdog", run_name="__main__")
"""


def _redact(text: str) -> str:
    return _EMAIL.sub("[redacted]", _TOKEN.sub("[redacted]", text))


def redact_text(text: str) -> str:
    """Replace email addresses and credential-shaped tokens in ``text`` with "[redacted]"."""
    return _redact(text)


def _safe(value: object) -> object:
    if isinstance(value, Mapping):
        return {
            _redact(str(key)): "[redacted]" if _SECRET_FIELD.search(str(key)) else _safe(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact(str(value))


def _module_root() -> str:
    loader = macpd.__loader__
    if isinstance(loader, zipimporter):
        return str(Path(loader.archive).resolve(strict=True) / loader.prefix)
    assert macpd.__file__ is not None
    return str(Path(macpd.__file__).resolve().parent.parent)


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (
        stat.S_IMODE(info.st_mode) != 0o700
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
    ):
        raise PermissionError("Managed session scratch must be a private directory")


class _UnsupportedProcessHost(AdapterError):
    code = "unsupported"
    detail = "The host cannot safely monitor managed processes."


async def _record(reader: asyncio.StreamReader) -> dict[str, Any]:
    line = await reader.readline()
    if not line:
        raise OSError(errno.EIO, "The process watchdog stopped before reporting its result")
    record = cast(dict[str, Any], json.loads(line))
    if record.get("error") == errno.ENOTSUP:
        raise _UnsupportedProcessHost(_UnsupportedProcessHost.detail)
    if "error" in record:
        raise OSError(record["error"], "The managed adapter process could not be supervised")
    return record


class _Pipes(asyncio.subprocess.SubprocessStreamProtocol):
    """Track helper exit separately from consumption of the provider streams."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(limit=2**16, loop=loop)
        self.exited = asyncio.Event()
        self.finished: asyncio.Future[None] = loop.create_future()
        self._open_fds = {0, 1, 2}

    def process_exited(self) -> None:
        super().process_exited()
        self.exited.set()
        self._mark_finished()

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        super().pipe_connection_lost(fd, exc)
        self._open_fds.discard(fd)
        self._mark_finished()

    def _mark_finished(self) -> None:
        # SubprocessStreamProtocol calls connection_lost for stdin alone as well
        # as the transport. Keep unread output reachable until all pipes close.
        if not self._open_fds and self.exited.is_set() and not self.finished.done():
            self.finished.set_result(None)


def _close_pipes(transport: asyncio.SubprocessTransport) -> None:
    for fd in (0, 1, 2):
        pipe = transport.get_pipe_transport(fd)
        if pipe is not None:
            pipe.close()


class _ManagedProcess:
    def __init__(
        self,
        transport: asyncio.SubprocessTransport,
        pipes: _Pipes,
        reader: asyncio.StreamReader,
        control: asyncio.StreamWriter,
        pid: int,
        started_at: datetime,
        revoke: Callable[[], None],
    ) -> None:
        self._transport = transport
        self._pipes = pipes
        self._control = control
        self._pid = pid
        self._started_at = started_at
        self._revoke = revoke
        self.stopping = False
        self._result = asyncio.create_task(self._observe(reader))

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def started_at(self) -> datetime:
        return self._started_at

    async def _observe(self, reader: asyncio.StreamReader) -> int:
        try:
            record = await _record(reader)
            return int(record["returncode"])
        finally:
            self.stopping = True
            self._control.close()
            await self._pipes.exited.wait()
            self._revoke()

    async def write(self, data: bytes) -> None:
        assert self._pipes.stdin is not None
        self._pipes.stdin.write(data)
        await self._pipes.stdin.drain()

    async def read_stdout(self, limit: int) -> bytes:
        assert self._pipes.stdout is not None
        return await self._pipes.stdout.read(limit)

    async def read_stderr(self, limit: int) -> bytes:
        assert self._pipes.stderr is not None
        return await self._pipes.stderr.read(limit)

    async def wait(self) -> int:
        return await asyncio.shield(self._result)

    async def terminate_group(self) -> None:
        if not self.stopping and not self._control.is_closing():
            self.stopping = True
            self._control.write_eof()
            self._revoke()
        try:
            await asyncio.wait_for(self.wait(), _START_TIMEOUT)
        finally:
            _close_pipes(self._transport)


class ManagedHost:
    """Launch adapters only through a watchdog that owns their process groups."""

    def __init__(
        self,
        scratch_root: Path,
        agent_ops_server: Callable[[str], StdioServer],
        revoke_agent_ops: Callable[[str], None],
    ) -> None:
        self._root = scratch_root.absolute()
        self._descriptor = agent_ops_server
        self._revoke = revoke_agent_ops
        self._credentials: set[str] = set()
        self._processes: dict[str, _ManagedProcess] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._reaping: set[str] = set()
        self._closed = False

    def scratch(self, session_id: str) -> Path:
        _private_directory(self._root)
        path = self._root / hashlib.sha256(session_id.encode()).hexdigest()
        _private_directory(path)
        return path

    def agent_ops_server(self, session_id: str) -> StdioServer:
        if self._closed:
            raise RuntimeError("The managed host is stopping")
        managed = self._processes.get(session_id)
        if session_id in self._reaping or (
            managed is not None and managed.stopping and not managed._result.done()
        ):
            raise RuntimeError("The managed session is stopping")
        descriptor = self._descriptor(session_id)
        self._credentials.add(session_id)
        return descriptor

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def log(self, message: str, *, fields: Mapping[str, object]) -> None:
        _LOG.info("%s %s", _redact(message), _safe(fields))

    async def launch(
        self,
        session_id: str,
        executable: Path,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
    ) -> _ManagedProcess:
        if not executable.is_absolute() or not cwd.is_absolute():
            raise OSError(
                errno.EINVAL, "The managed executable and working directory must be absolute"
            )
        if TOKEN_ENV in env or SOCKET_ENV in env:
            raise OSError(errno.EINVAL, "Agent Ops credentials belong to the MCP child")
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            if self._closed:
                raise RuntimeError("The managed host is stopping")
            previous = self._processes.get(session_id)
            if previous is not None:
                if not previous._result.done():
                    raise OSError(
                        errno.EBUSY, "A managed process is already running for this session"
                    )
                await previous.terminate_group()
                self._processes.pop(session_id, None)
            request = (
                json.dumps([str(executable), list(args), str(cwd), dict(env)]).encode("ascii")
                + b"\n"
            )
            managed = await self._spawn(session_id, self.scratch(session_id), request)
            self._processes[session_id] = managed
            managed._result.add_done_callback(
                lambda task: self._finished(session_id, managed, task)
            )
            managed._pipes.finished.add_done_callback(lambda _: self._forget(session_id, managed))
            return managed

    async def _spawn(self, session_id: str, scratch: Path, request: bytes) -> _ManagedProcess:
        parent, child = socket.socketpair()
        control = None
        transport = None
        loop = asyncio.get_running_loop()
        pipes = _Pipes(loop)
        try:
            with child:
                transport, _ = await loop.subprocess_exec(
                    lambda: pipes,
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    "-c",
                    _BOOTSTRAP,
                    _module_root(),
                    str(child.fileno()),
                    str(scratch),
                    pass_fds=(child.fileno(),),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    env={},
                )
            reader, control = await asyncio.open_connection(sock=parent)
            control.write(request)
            await control.drain()
            record = await asyncio.wait_for(_record(reader), timeout=_START_TIMEOUT)
            return _ManagedProcess(
                transport,
                pipes,
                reader,
                control,
                int(record["pid"]),
                datetime.fromisoformat(record["started_at"]),
                lambda: self._revoke_binding(session_id),
            )
        except BaseException:
            if control is None:
                parent.close()
            else:
                control.close()
            if transport is not None:
                _close_pipes(transport)
                await pipes.exited.wait()
            self._revoke_binding(session_id)
            raise

    def _finished(self, session_id: str, managed: _ManagedProcess, task: asyncio.Task[int]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.log("Managed process watchdog failed", fields={"session": session_id})
        self._forget(session_id, managed)

    def _forget(self, session_id: str, managed: _ManagedProcess) -> None:
        if (
            self._processes.get(session_id) is managed
            and managed._result.done()
            and managed._pipes.finished.done()
        ):
            del self._processes[session_id]

    def _revoke_binding(self, session_id: str) -> None:
        if session_id in self._credentials:
            self._revoke(session_id)
            self._credentials.discard(session_id)

    async def reap_session(self, session_id: str) -> None:
        """Revoke the binding and wait for cleanup, including an earlier service's watchdog."""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            self._reaping.add(session_id)
            try:
                self._revoke_binding(session_id)
                managed = self._processes.get(session_id)
                if managed is not None:
                    try:
                        await managed.terminate_group()
                    finally:
                        if managed._result.done():
                            self._processes.pop(session_id, None)
                await asyncio.wait_for(
                    self._wait_for_previous(self.scratch(session_id)), _START_TIMEOUT
                )
            finally:
                self._reaping.discard(session_id)

    @staticmethod
    async def _wait_for_previous(scratch: Path) -> None:
        fd = open_lock(scratch)
        try:
            while not try_lock(fd):
                await asyncio.sleep(POLL)
        finally:
            os.close(fd)

    async def close(self) -> None:
        self._closed = True
        sessions = set(self._locks) | self._processes.keys() | self._credentials
        results = await asyncio.gather(
            *(self.reap_session(sid) for sid in sessions), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
