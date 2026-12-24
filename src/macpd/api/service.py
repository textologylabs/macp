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
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from macpd import registry
from macpd.agentops import private as agent_ops_private
from macpd.agentops.credentials import PATH as AGENT_OPS_PATH
from macpd.agentops.credentials import SessionCredentials
from macpd.identity import Attester, Registration
from macpd.sessions.adapter import StdioServer
from macpd.store.kernel import EVENT_RETENTION, Fault, Object, Principal, Store
from macpd.store.private import private_directory, verify_path, writer_lock
from macpd.store.wire import MAX_BODY, WireError, encode, invalid, number, unauthorized
from macpd.store.workspace import Workspace

from . import routing
from .routing import EventStream, negotiate, route

if TYPE_CHECKING:
    from macpd.sessions.runtime import SessionConfig, SessionRuntime

_MAX_UNIX_PATH = 103  # Darwin sun_path has 104 bytes including the terminator.
_MAX_URI = 4096
_MAX_HEADERS = 16 * 1024
_MAX_CONNECTIONS = 64
# Connections the socket queues before the service accepts them. A client may open several at
# once, and socketserver's default of 5 refuses the rest. The kernel may cap this lower.
LISTEN_BACKLOG = 128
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


def _request(reader: BufferedIOBase, *, session_writes: bool = False) -> _Request | None:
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
        (method not in (b"GET", b"POST", b"PATCH") and not (session_writes and method == b"DELETE"))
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
    return _Request(method.decode("ascii"), target.decode("ascii"), headers, size)


def _validate_body_headers(request: _Request, *, session_writes: bool) -> None:
    if request.method == "GET":
        if request.size != 0:
            raise invalid()
    elif request.size == 0:
        if request.method != "DELETE" and not (
            session_writes and routing.session_write_allows_empty(request.method, request.target)
        ):
            raise invalid()
    elif not _CONTENT_TYPE.fullmatch(request.headers.get("content-type", "")):
        raise invalid()


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    block_on_close = True

    def __init__(
        self, path: Path, store: Store, *, activate: bool = True, backlog: int = LISTEN_BACKLOG
    ):
        self.request_queue_size = backlog
        self.store = store
        self.sessions: SessionRuntime | None = None
        self.agent_credentials = SessionCredentials()
        self.generation = uuid4().hex
        self.clients: set[socket.socket] = set()
        self.client_lock = threading.Lock()
        super().__init__(str(path), _Connection, bind_and_activate=False)
        try:
            self.server_bind()
            path.chmod(0o600)
            if activate:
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
                runtime = self.unix.sessions
                request = _request(self.rfile, session_writes=runtime is not None)
                if request is None:
                    return
                _validate_body_headers(request, session_writes=runtime is not None)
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
                    if negotiating and runtime is None:
                        self.session = None
                    elif not negotiating:
                        self.require_session(session, request, token)
                raw = self.rfile.read(request.size)
                if len(raw) != request.size:
                    raise invalid()
                with store.condition:
                    if store.closed:
                        raise WireError(503, "maintenance", "The service is stopping.")
                    principal = store.authenticate(token)
                    if negotiating and runtime is not None:
                        starting = (
                            not routing.is_session_offer(raw)
                            if "macp-session" in request.headers
                            else routing.is_session_start(raw)
                        )
                        if starting:
                            self.require_session(session, request, token)
                            negotiating = False
                    if negotiating:
                        self.session = None
                        leases = store.consumer_leases(principal)
                        minor, capabilities = negotiate(raw)
                        self.session = _Session(
                            secrets.token_urlsafe(32), token, capabilities, leases
                        )
                        result: tuple[int, Object] | EventStream | None = (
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
                        principal = replace(principal, leases=session.leases)
                        result = (
                            route(
                                store,
                                principal,
                                session.capabilities,
                                request.method,
                                request.target,
                                raw,
                                request.headers.get("last-event-id"),
                            )
                            if runtime is None
                            else None
                        )
                if result is None:
                    assert runtime is not None and session is not None
                    bound_leases = session.leases

                    def authorize_managed() -> Principal:
                        with store.condition:
                            if store.closed:
                                raise WireError(503, "maintenance", "The service is stopping.")
                            return replace(store.authenticate(token), leases=bound_leases)

                    # The loop needs the store condition to apply manager transitions.
                    result = routing.session_write_route(
                        runtime,
                        session.capabilities,
                        request.method,
                        request.target,
                        raw,
                        authorize=authorize_managed,
                    )
                    if result is None:
                        with store.condition:
                            principal = authorize_managed()
                            result = route(
                                store,
                                principal,
                                session.capabilities,
                                request.method,
                                request.target,
                                raw,
                                request.headers.get("last-event-id"),
                                runtime=runtime,
                            )
                if isinstance(result, EventStream):
                    assert session is not None
                    self.stream(session, result)
                    return
                self.respond(*result, close=close)
            except (OSError, DropResponse):
                return
            except (sqlite3.Error, WireError) as error:
                if isinstance(error, sqlite3.Error):
                    error = WireError(503, "storage_unavailable", "Local storage is unavailable.")
                    close = True
                if raw is None:
                    close = True
                    if request is not None and request.size:
                        # A client still sending a framed body can lose the error to a broken pipe.
                        try:
                            self.rfile.read(request.size)
                        except OSError:
                            return
                self.error(error, request_id, close)
            if close:
                return

    @staticmethod
    def require_session(session: _Session | None, request: _Request, token: str) -> None:
        if (
            session is None
            or not secrets.compare_digest(session.credential, token)
            or not secrets.compare_digest(
                session.session_id, request.headers.get("macp-session", "")
            )
        ):
            raise unauthorized()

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

    def __init__(
        self,
        workspace: Workspace,
        fault: Fault | None = None,
        *,
        sessions: SessionConfig | None = None,
        backlog: int = LISTEN_BACKLOG,
    ):
        if isinstance(backlog, bool) or not isinstance(backlog, int) or backlog < 1:
            raise ValueError("Expected a listen backlog of at least 1")
        self._resources = ExitStack()
        self._stop_lock = threading.Lock()
        try:
            home = private_directory(workspace.path)
            self._resources.enter_context(writer_lock(home))
            self._store = Store(workspace, fault)
            self._resources.callback(self._store.database.close)
            local_socket = home / "macpd.sock"
            self.socket_path = local_socket
            if len(os.fsencode(local_socket)) > _MAX_UNIX_PATH:
                key = hashlib.sha256(os.fsencode(home)).hexdigest()[:32]
                socket_home = private_directory(Path("/tmp") / f"macpd-{os.getuid()}-{key}")
                self.socket_path = socket_home / "macpd.sock"
                self._resources.callback(_remove_socket_directory, socket_home)
            if self.socket_path.exists() or self.socket_path.is_symlink():
                verify_path(self.socket_path, 0o600, stat.S_ISSOCK)
                self.socket_path.unlink()
            self._resources.callback(self.socket_path.unlink, missing_ok=True)
            self._server = _UnixServer(
                self.socket_path, self._store, activate=sessions is None, backlog=backlog
            )
            self._resources.callback(self._server.server_close)
            if sessions is not None:
                from macpd.sessions.runtime import SessionRuntime

                runtime = SessionRuntime(
                    sessions, self._store, self.agent_ops_server, self.revoke_agent_ops
                )
                self._server.sessions = runtime
                self._resources.callback(runtime.close)
                self._server.server_activate()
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
        with self._stop_lock:
            if self._store.closed:
                return
            if self._server.sessions is not None:
                self._server.sessions.fence()
            with self._store.condition:
                self._store.closed = True
                self._store.condition.notify_all()
            try:
                self._server.shutdown()
            finally:
                self._server.interrupt_clients()
                try:
                    self._thread.join()
                    if self._server.sessions is not None:
                        # Close the listener before waiting for managed quit grace.
                        self._server.socket.close()
                finally:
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

    def register_endpoint(
        self, label: str, title: str, *, host_ref: str | None = None, token: str | None = None
    ) -> Registration:
        """Open registration. Send ``token`` to get the same address for a host reference."""
        with self._store.condition:
            return self._store.identity.register(label, title, host_ref, token)

    def attest_endpoint(self, endpoint_id: str, attester: Attester) -> bool:
        return self._store.identity.attest(endpoint_id, attester)

    def set_presence(self, endpoint_id: str, presence: str) -> None:
        with self._store.condition:
            self._store.identity.set_presence(endpoint_id, presence)

    def describe_endpoint(self, endpoint_id: str) -> Object:
        with self._store.condition:
            return self._store.identity.describe(endpoint_id)

    def endpoint_capabilities(self, endpoint_id: str) -> Object:
        """What the endpoint can do: its provider's capabilities, with their versions."""
        with self._store.condition:
            return registry.endpoint_capabilities(self._store, endpoint_id)

    def directory(self, token: str) -> Object:
        with self._store.condition:
            return self._store.identity.directory(self._store.authenticate(token))

    def join_requests(self, token: str) -> Object:
        with self._store.condition:
            return self._store.identity.join_requests(self._store.authenticate(token))

    def accept_join(
        self, token: str, request_id: str, code: str, *, replace: bool = False
    ) -> Object:
        with self._store.condition:
            principal = self._store.authenticate(token)
            return self._store.identity.accept(principal, request_id, code, replace=replace)

    def set_standing_trust(self, token: str, label: str, *, enabled: bool) -> Object:
        with self._store.condition:
            principal = self._store.authenticate(token)
            return self._store.identity.set_standing_trust(principal, label, enabled=enabled)


def _remove_socket_directory(path: Path) -> None:
    # Remove only the owned directory if empty. Preserve any unexpected entry.
    try:
        path.rmdir()
    except OSError:
        pass


def start_service(
    workspace: Workspace,
    *,
    fault: Fault | None = None,
    sessions: SessionConfig | None = None,
    backlog: int = LISTEN_BACKLOG,
) -> Service:
    """Start an isolated local daemon in the caller's process.

    ``backlog`` is how many connections the socket queues before the service accepts them.
    """
    return Service(workspace, fault, sessions=sessions, backlog=backlog)
