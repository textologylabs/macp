"""HTTP/1.1 with connection-bound sessions on a private Unix socket."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import stat
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from http import HTTPStatus
from io import BufferedIOBase
from pathlib import Path
from types import TracebackType
from typing import cast
from uuid import uuid4

from macpd.agentops import private as agent_ops_private
from macpd.agentops.credentials import PATH as AGENT_OPS_PATH
from macpd.agentops.credentials import SessionCredentials
from macpd.sessions.adapter import StdioServer
from macpd.store.kernel import EVENT_RETENTION, Fault, Object, Store
from macpd.store.private import private_directory, verify_path, writer_lock
from macpd.store.wire import MAX_BODY, WireError, encode, invalid, number, unauthorized
from macpd.store.workspace import Workspace

from .routing import EventStream, negotiate, route

_MAX_UNIX_PATH = 103  # Darwin sun_path has 104 bytes including the terminator.
_MAX_URI = 4096
_MAX_HEADERS = 16 * 1024
_MAX_CONNECTIONS = 64
_HEARTBEAT_SECONDS = 15.0
_HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):([\t\x20-\x7e]*)\r\n")
_CONTENT_TYPE = re.compile(r'application/json(?:[ \t]*;[ \t]*charset=(?:"utf-8"|utf-8))?', re.I)


class DropResponse(Exception):
    """Fault injector signal for losing the connection after durable commit."""


@dataclass(frozen=True)
class _Request:
    method: str
    target: str
    headers: dict[str, str]
    size: int


@dataclass(frozen=True)
class _Session:
    session_id: str
    credential: str
    capabilities: frozenset[str]
    leases: dict[str, str]


def _oversize() -> WireError:
    return WireError(413, "payload_too_large", "A request exceeds the service size limit.")


def _request(reader: BufferedIOBase) -> _Request | None:
    line = reader.readline(_MAX_URI + 64)
    if not line:
        return None
    if len(line) == _MAX_URI + 64:
        raise _oversize()
    parts = line.removesuffix(b"\r\n").split(b" ")
    if len(parts) != 3 or not line.endswith(b"\r\n"):
        raise invalid()
    method, target, version = parts
    if len(target) > _MAX_URI:
        raise _oversize()
    if (
        method not in (b"GET", b"POST", b"PATCH")
        or version != b"HTTP/1.1"
        or not target.startswith(b"/")
        or target.startswith(b"//")
        or b"#" in target
        or re.search(rb"[^\x21-\x7e]", target)
    ):
        raise invalid()
    headers: dict[str, str] = {}
    remaining = _MAX_HEADERS
    while True:
        line = reader.readline(remaining + 1)
        remaining -= len(line)
        if remaining < 0:
            raise _oversize()
        if line == b"\r\n":
            break
        match = _HEADER.fullmatch(line)
        if match is None:
            raise invalid()
        name = match[1].decode("ascii").lower()
        if name in headers:
            raise invalid()
        headers[name] = match[2].decode("ascii").strip(" \t")
    if "transfer-encoding" in headers or "expect" in headers:
        raise invalid()
    if not headers.get("host"):
        raise invalid()
    size = number(headers.get("content-length", "0"))
    if size > MAX_BODY:
        raise _oversize()
    if method == b"GET":
        if size != 0:
            raise invalid()
    elif size == 0 or not _CONTENT_TYPE.fullmatch(headers.get("content-type", "")):
        raise invalid()
    return _Request(method.decode("ascii"), target.decode("ascii"), headers, size)


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, path: Path, store: Store):
        self.store = store
        self.agent_credentials = SessionCredentials()
        self.generation = uuid4().hex
        self.clients: set[socket.socket] = set()
        self.client_lock = threading.Lock()
        super().__init__(str(path), _Connection, bind_and_activate=False)
        try:
            self.server_bind()
            path.chmod(0o600)
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: str
    ) -> None:
        assert isinstance(request, socket.socket)
        with self.client_lock:
            admit = len(self.clients) < _MAX_CONNECTIONS
            if admit:
                self.clients.add(request)
        if admit:
            super().process_request(request, client_address)
            return
        data = encode(
            dict(
                error=dict(
                    code="throttled",
                    message="The local connection limit is reached.",
                    requestId=uuid4().hex,
                    retryAfterSeconds=1,
                )
            )
        )
        header = (
            "HTTP/1.1 429 Too Many Requests\r\nContent-Type: application/json; charset=utf-8\r\n"
            "Cache-Control: no-store\r\nRetry-After: 1\r\nConnection: close\r\n"
            f"Content-Length: {len(data)}\r\n\r\n"
        )
        try:
            request.settimeout(0.05)
            request.sendall(header.encode("ascii") + data)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: str
    ) -> None:
        assert isinstance(request, socket.socket)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.client_lock:
                self.clients.discard(request)

    def interrupt_clients(self) -> None:
        with self.client_lock:
            for client in self.clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle_error(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: str
    ) -> None:
        # The response and server lifecycle are observable, and request data must
        # never leak into stderr through a default request traceback.
        pass


class _Connection(socketserver.StreamRequestHandler):
    timeout = 20
    session: _Session | None = None

    @property
    def unix(self) -> _UnixServer:
        return cast(_UnixServer, self.server)

    def handle(self) -> None:
        while True:
            request_id = uuid4().hex
            request: _Request | None = None
            raw: bytes | None = None
            close = False
            try:
                request = _request(self.rfile)
                if request is None:
                    return
                close = "close" in {
                    value.strip().lower()
                    for value in request.headers.get("connection", "").split(",")
                }
                authorization = request.headers.get("authorization", "").split(" ")
                if len(authorization) != 2 or authorization[0].lower() != "bearer":
                    raise unauthorized()
                token = authorization[1]
                store = self.unix.store
                if request.method == "POST" and request.target == AGENT_OPS_PATH:
                    close = True
                    with store.condition:
                        if store.closed:
                            raise WireError(503, "maintenance", "The service is stopping.")
                        pending = agent_ops_private.begin(store, self.unix.agent_credentials, token)
                    if "macp-session" in request.headers:
                        raise invalid()
                    raw = self.rfile.read(request.size)
                    if len(raw) != request.size:
                        raise invalid()
                    with store.condition:
                        if store.closed:
                            raise WireError(503, "maintenance", "The service is stopping.")
                        agent_result = agent_ops_private.finish(
                            store, self.unix.agent_credentials, token, pending, raw
                        )
                    self.respond(200, agent_result, close=True)
                    return
                with store.condition:
                    if store.closed:
                        raise WireError(503, "maintenance", "The service is stopping.")
                    principal = store.authenticate(token)
                    session = self.session
                    negotiating = request.method == "POST" and request.target == "/v3/sessions"
                    if negotiating:
                        self.session = None
                    elif (
                        session is None
                        or not secrets.compare_digest(session.credential, token)
                        or not secrets.compare_digest(
                            session.session_id,
                            request.headers.get("macp-session", ""),
                        )
                    ):
                        raise unauthorized()
                raw = self.rfile.read(request.size)
                if len(raw) != request.size:
                    raise invalid()
                with store.condition:
                    if store.closed:
                        raise WireError(503, "maintenance", "The service is stopping.")
                    principal = store.authenticate(token)
                    if negotiating:
                        leases = store.consumer_leases(principal)
                        minor, capabilities = negotiate(raw)
                        self.session = _Session(
                            secrets.token_urlsafe(32), token, capabilities, leases
                        )
                        result: tuple[int, Object] | EventStream = (
                            200,
                            dict(
                                version={"major": 3, "minor": minor},
                                capabilities=sorted(self.session.capabilities),
                                serviceBuild="macpd-local",
                                generation=self.unix.generation,
                                workspaceId=store.workspace.workspace_id,
                                endpointId=principal.endpoint_id,
                                sessionId=self.session.session_id,
                                consumerIds=list(leases),
                            ),
                        )
                    else:
                        assert session is not None
                        result = route(
                            store,
                            replace(principal, leases=session.leases),
                            session.capabilities,
                            request.method,
                            request.target,
                            raw,
                            request.headers.get("last-event-id"),
                        )
                if isinstance(result, EventStream):
                    assert session is not None
                    self.stream(session, result)
                    return
                self.respond(*result, close=close)
            except (OSError, DropResponse):
                return
            except sqlite3.Error:
                self.error(
                    WireError(503, "storage_unavailable", "Local storage is unavailable."),
                    request_id,
                    True,
                )
                return
            except WireError as error:
                if raw is None:
                    close = True
                    if error.status == 401 and request is not None:
                        # Drain only the framed, size-checked body. Closing while the
                        # client is still sending it can hide the 401 behind a broken pipe.
                        try:
                            self.rfile.read(request.size)
                        except OSError:
                            return
                self.error(error, request_id, close)
            if close:
                return

    def error(self, error: WireError, request_id: str, close: bool) -> None:
        envelope = dict(
            error=dict(
                code=error.code, message=error.message, requestId=request_id, **error.details
            )
        )
        try:
            self.respond(
                error.status, envelope, close=close, retry=error.details.get("retryAfterSeconds")
            )
        except OSError:
            pass

    def respond(self, status: int, body: Object, *, close: bool, retry: int | None = None) -> None:
        data = encode(body)
        reason = HTTPStatus(status).phrase
        connection = "Connection: close\r\n" if close else ""
        retry_header = f"Retry-After: {retry}\r\n" if retry is not None else ""
        head = (
            f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json; charset=utf-8\r\n"
            f"Cache-Control: no-store\r\nContent-Length: {len(data)}\r\n"
            f"{connection}{retry_header}\r\n"
        )
        self.wfile.write(head.encode("ascii") + data)

    def stream(self, session: _Session, stream: EventStream) -> None:
        store = self.unix.store
        consumer_id = stream.consumer_id
        try:
            with store.condition:
                principal = replace(store.authenticate(session.credential), leases=session.leases)
                consumer = store.consumer(principal, consumer_id)
                lease = consumer["lease"]
                snapshot = consumer["event_position"]
                cursor = stream.after
                resync = (
                    cursor is None
                    or cursor > snapshot
                    or cursor < max(0, snapshot - EVENT_RETENTION)
                )
                if resync:
                    cursor = snapshot
            self.wfile.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
            )
            assert cursor is not None
            delay = time.monotonic() + _HEARTBEAT_SECONDS
            while True:
                with store.condition:
                    if store.closed:
                        return
                    principal = replace(
                        store.authenticate(session.credential), leases=session.leases
                    )
                    consumer = store.consumer(principal, consumer_id)
                    if consumer["lease"] != lease:
                        return
                    high = consumer["event_position"]
                    if high - max(cursor, snapshot) > 128:
                        return
                    if resync:
                        frame = self.frame(consumer_id, cursor, "resync")
                        resync = False
                    elif cursor < high:
                        replay_high = snapshot if cursor < snapshot else high
                        events = store.event_rows(consumer_id, cursor, replay_high)
                        if not events or events[0]["cursor"] != cursor + 1:
                            cursor = high
                            resync = True
                            continue
                        # Check the first event under current authority immediately
                        # before writing it. Advance past suppressed hints.
                        event = events[0]
                        cursor = event["cursor"]
                        if not store.event_entitled(principal, event):
                            continue
                        frame = self.frame(consumer_id, cursor, event["kind"])
                    else:
                        wait = delay - time.monotonic()
                        if wait > 0:
                            store.condition.wait(timeout=wait)
                            continue
                        frame = b": heartbeat\n\n"
                self.wfile.write(frame)
                delay = time.monotonic() + _HEARTBEAT_SECONDS
        except (WireError, OSError, sqlite3.Error):
            return

    @staticmethod
    def frame(consumer_id: str, cursor: int, kind: str) -> bytes:
        data = encode(dict(kind=kind, consumerId=consumer_id, cursor=cursor))
        return f"id: {cursor}\nevent: hint\ndata: ".encode("ascii") + data + b"\n\n"


class Service:
    """Running service and trusted control-plane operations."""

    def __init__(self, workspace: Workspace, fault: Fault | None = None):
        self._resources = ExitStack()
        try:
            home = private_directory(workspace.path)
            self._resources.enter_context(writer_lock(home))
            self._store = Store(workspace, fault)
            self._resources.callback(self._store.database.close)
            local_socket = home / "macpd.sock"
            self.socket_path = local_socket
            if len(os.fsencode(local_socket)) > _MAX_UNIX_PATH:
                key = hashlib.sha256(os.fsencode(home)).hexdigest()[:32]
                runtime = private_directory(Path("/tmp") / f"macpd-{os.getuid()}-{key}")
                self.socket_path = runtime / "macpd.sock"
                self._resources.callback(_remove_socket_directory, runtime)
            if self.socket_path.exists() or self.socket_path.is_symlink():
                verify_path(self.socket_path, 0o600, stat.S_ISSOCK)
                self.socket_path.unlink()
            self._resources.callback(self.socket_path.unlink, missing_ok=True)
            self._server = _UnixServer(self.socket_path, self._store)
            self._resources.callback(self._server.server_close)
            self._thread = threading.Thread(
                target=lambda: self._server.serve_forever(poll_interval=0.05),
                name="macpd",
                daemon=True,
            )
            self._thread.start()
        except BaseException:
            self._resources.close()
            raise

    def stop(self) -> None:
        """Fence requests, shut down client sockets, and release the writer lock."""
        with self._store.condition:
            if self._store.closed:
                return
            self._store.closed = True
            self._store.condition.notify_all()
        self._server.shutdown()
        self._server.interrupt_clients()
        self._thread.join()
        self._resources.close()

    def __enter__(self) -> Service:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.stop()

    def agent_ops_server(self, session_id: str) -> StdioServer:
        """Rotate the MCP binding before dispatch to a new turn.

        The host puts this descriptor's environment only on the bundled MCP child.
        """
        with self._store.condition:
            if self._store.closed:
                raise RuntimeError("The service is stopping.")
            return self._server.agent_credentials.descriptor(session_id, self.socket_path)

    def revoke_agent_ops(self, session_id: str) -> None:
        """Fence the old MCP child before moving a session to a new turn or owner."""
        with self._store.condition:
            self._server.agent_credentials.revoke(session_id)

    def set_membership(self, endpoint_id: str, room_id: str, *, active: bool) -> None:
        with self._store.condition:
            self._store.set_membership(endpoint_id, room_id, active)

    def rotate_credential(self, endpoint_id: str) -> str:
        with self._store.condition:
            token = self._store.rotate(endpoint_id, revoke=False)
            assert token is not None
            return token

    def revoke_credential(self, endpoint_id: str) -> None:
        with self._store.condition:
            self._store.rotate(endpoint_id, revoke=True)

    def add_consumer(self, endpoint_id: str, consumer_id: str, *, scope: str | None = None) -> None:
        with self._store.condition:
            self._store.add_consumer(endpoint_id, consumer_id, scope)

    def fence_consumer(self, consumer_id: str) -> None:
        with self._store.condition:
            self._store.fence_consumer(consumer_id)

    def bind_source(self, topic_id: str, source_id: str, revision: str, text: str) -> None:
        with self._store.condition:
            self._store.bind_source(topic_id, source_id, revision, text)

    def revoke_source(self, topic_id: str, source_id: str, revision: str) -> None:
        with self._store.condition:
            self._store.revoke_source(topic_id, source_id, revision)

    def add_direct(
        self, conversation_id: str, topic_id: str, participants: tuple[str, str]
    ) -> None:
        with self._store.condition:
            self._store.add_direct(conversation_id, topic_id, participants)

    def ensure_direct_endpoint(
        self, endpoint_id: str, conversation_id: str, topic_id: str, *, guided: bool | None = None
    ) -> str:
        with self._store.condition:
            return self._store.ensure_direct_endpoint(
                endpoint_id, conversation_id, topic_id, guided=guided
            )

    def disconnect_direct_endpoint(self, endpoint_id: str, conversation_id: str) -> None:
        with self._store.condition:
            self._store.disconnect_direct_endpoint(endpoint_id, conversation_id)


def _remove_socket_directory(path: Path) -> None:
    # Remove only the owned directory if empty. Preserve any unexpected entry.
    try:
        path.rmdir()
    except OSError:
        pass


def start_service(workspace: Workspace, *, fault: Fault | None = None) -> Service:
    """Start an isolated local daemon in the caller's process."""
    return Service(workspace, fault)
