"""Start, check, bound and stop provider and connector programs through the service host."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, cast, get_args

from macpd.sessions.adapter import AdapterError, Host, ManagedProcess, ReasonCode, SessionSpec

from .channel import (
    Channel,
    ChannelFailure,
    Object,
    OversizeMessage,
    ProtocolViolation,
    RemoteError,
    RequestExpired,
)
from .isolation import Isolation, minimal_environment, platform_isolation
from .programs import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    Command,
    ConnectorRef,
    ConnectorSetup,
)

Role = Literal["provider", "connector"]
NotificationHandler = Callable[["Program", Object], Awaitable[None]]
LostListener = Callable[[frozenset[str], ReasonCode], Awaitable[None]]

_METHOD_NOT_FOUND = -32601
_SESSION_FAILURE = -32000
_MAX_DETAIL = 512
_REASONS: frozenset[str] = frozenset(get_args(ReasonCode))
_DETAILS: dict[ReasonCode, str] = {
    "not-installed": "The connector program for this provider is not installed.",
    "program-changed": (
        "A program this provider uses has changed since it was recorded, and detecting it again "
        "found no program the service may start. Record the program again to use it."
    ),
    "update-needed": "The program does not speak a supported protocol version.",
    "launch-failed": "The program could not be started or did not complete its handshake.",
    "stream-invalid": "The program stopped or sent invalid data.",
    "timeout": "The program did not answer in time.",
    "unsupported": "The program does not offer this interface or capability.",
    "app-quit": "The service is stopping its programs.",
}


def _detail(code: ReasonCode) -> str:
    return _DETAILS.get(code, "The program reported a failure.")


class ProgramError(AdapterError):
    def __init__(self, code: ReasonCode, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail if detail is not None else _detail(code)
        super().__init__(self.detail)


class MethodNotFound(ProgramError):
    """The program answered -32601: the interface or capability is absent."""

    def __init__(self) -> None:
        super().__init__("unsupported", "The program does not offer this interface or capability.")


def wire_spec(spec: SessionSpec) -> dict[str, object]:
    """The camelCase wire form of a session spec. Only the folder changes type."""
    return {**spec, "folder": str(spec["folder"])}


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _fresh(result: Object, ping_id: str, sent_at: str) -> bool:
    """Whether a pong answers this ping: the same id, the same sentAt and an answeredAt."""
    answered_at = result.get("answeredAt")
    return (
        result.get("pingId") == ping_id
        and result.get("sentAt") == sent_at
        and isinstance(answered_at, str)
        and bool(answered_at)
    )


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _version(value: object) -> tuple[int, int] | None:
    if isinstance(value, dict) and _integer(value.get("major")) and _integer(value.get("minor")):
        return value["major"], value["minor"]
    return None


class Program:
    """One running provider or connector program and its channel."""

    def __init__(
        self,
        processes: ProcessHost,
        key: str,
        role: Role,
        process: ManagedProcess,
        token: str,
        ref: ConnectorRef | None = None,
    ) -> None:
        self._processes = processes
        self.key = key
        self.role: Role = role
        self.process = process
        self.pid = process.pid
        self.ref = ref
        self.interfaces: frozenset[str] = frozenset()
        self.capabilities: dict[str, tuple[int, int]] = {}
        self.available = False
        self.reason: ReasonCode | None = None
        self.stopping = False
        self._token = token
        self._in_flight = 0
        self._reaped: asyncio.Task[None] | None = None
        self.missed_pongs = 0
        # The core loop time of the last fresh pong.
        self.last_pong: float | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self.channel = Channel(
            process,
            max_message=processes.limits.max_message,
            notification=lambda method, params: processes._notification(self, method, params),
            closed=lambda failure: processes._lost(self, failure),
        )

    def __repr__(self) -> str:
        return (
            f"Program(key={self.key!r}, role={self.role!r}, pid={self.pid}, "
            f"available={self.available})"
        )

    async def request(self, method: str, params: Object, *, timeout: float | None = None) -> Object:
        if not self.available:
            raise ProgramError(self.reason or "stream-invalid")
        self._in_flight += 1
        self._processes._activity(self)
        try:
            return await self.channel.request(
                method,
                params,
                self._processes.limits.request_timeout if timeout is None else timeout,
            )
        except RemoteError as error:
            raise _remote(error) from None
        except ChannelFailure as failure:
            raise ProgramError(failure.reason) from None
        except OversizeMessage:
            raise ProgramError("stream-invalid", "The message exceeds the size limit.") from None
        finally:
            self._in_flight -= 1
            self._processes._activity(self)


def _remote(error: RemoteError) -> ProgramError:
    if error.code == _METHOD_NOT_FOUND:
        return MethodNotFound()
    if error.code == _SESSION_FAILURE and error.data is not None:
        reason, detail = error.data.get("reason"), error.data.get("detail")
        if isinstance(reason, str) and reason in _REASONS:
            # The detail reaches the owner, so it keeps the contract's bound.
            bounded = isinstance(detail, str) and 0 < len(detail) <= _MAX_DETAIL
            return ProgramError(cast(ReasonCode, reason), detail if bounded else None)
    return ProgramError("stream-invalid", "The program answered with an unexpected error.")


class ProcessHost:
    """Own the provider's programs. Every launch goes through the service's Host."""

    def __init__(
        self,
        host: Host,
        setup: ConnectorSetup,
        *,
        release: Callable[[str], Awaitable[None]],
        isolation: Isolation | None = None,
    ) -> None:
        self._host = host
        self.setup = setup
        self.limits = setup.limits
        self._release = release
        self._isolation = isolation if isolation is not None else platform_isolation()
        self._programs: dict[str, Program] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._failed: dict[str, float] = {}
        self._bindings: dict[str, tuple[Program, dict[str, object]]] = {}
        self._handlers: dict[str, NotificationHandler] = {}
        self._listeners: list[LostListener] = []
        self._idle: dict[str, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        # Keepalive loops run for a program's whole life, so they are kept apart from _tasks.
        self._keepalives: set[asyncio.Task[None]] = set()
        self._closed = False

    # Lookup

    @property
    def programs(self) -> Mapping[str, Program]:
        """Running programs by key, as a snapshot."""
        return dict(self._programs)

    async def provider_program(self) -> Program:
        command = self.setup.provider.command
        if command is None:
            raise ProgramError("unsupported", "The provider has no program of its own.")
        return await self._program(f"provider:{self.setup.provider.id}", "provider", command, None)

    async def connector_ref(self, spec: SessionSpec) -> ConnectorRef:
        """Ask the provider program which connector to use, or use the manifest connector."""
        if self.setup.provider.command is None:
            return self.setup.provider.connector
        program = await self.provider_program()
        result = await program.request("provider/connector", {"session": wire_spec(spec)})
        connector = result.get("connector")
        if not isinstance(connector, dict) or not isinstance(connector.get("id"), str):
            raise ProgramError("stream-invalid", "The provider named no connector.")
        settings = connector.get("settings")
        if settings is not None and not isinstance(settings, dict):
            raise ProgramError("stream-invalid", "The provider sent invalid connector settings.")
        return ConnectorRef(connector["id"], settings)

    async def connector_program(self, ref: ConnectorRef, session_id: str) -> Program:
        """The connector program for a session.

        In provider scope one process serves every session of a connector id, so it
        keeps the settings it was started with. A later session whose provider names
        other settings shares that process; the difference is logged.
        """
        program = self.setup.connectors.get(ref.id)
        if program is None:
            raise ProgramError("not-installed")
        if self.setup.provider.process_scope == "session":
            key = f"session:{session_id}"
        else:
            key = f"connector:{self.setup.provider.id}:{ref.id}"
        return await self._program(key, "connector", program.command, ref)

    # Bindings

    def bind(self, session_id: str, program: Program, wire_session: dict[str, object]) -> None:
        if not program.available:
            raise ProgramError(program.reason or "stream-invalid")
        self._bindings[session_id] = (program, wire_session)
        self._activity(program)

    def unbind(self, session_id: str) -> None:
        binding = self._bindings.pop(session_id, None)
        if binding is not None:
            self._activity(binding[0])

    def bound(self, session_id: str) -> Program | None:
        binding = self._bindings.get(session_id)
        if binding is None or not binding[0].available:
            return None
        return binding[0]

    def wire_session(self, session_id: str) -> dict[str, object] | None:
        binding = self._bindings.get(session_id)
        return None if binding is None else binding[1]

    def on_notification(self, method: str, handler: NotificationHandler) -> None:
        self._handlers[method] = handler

    def on_lost(self, listener: LostListener) -> None:
        self._listeners.append(listener)

    async def release(self, session_id: str) -> None:
        """Release host-owned side effects of a session, such as its credential."""
        await self._release(session_id)

    # Starting

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def _program(
        self, key: str, role: Role, command: Command, ref: ConnectorRef | None
    ) -> Program:
        async with self._lock(key):
            if self._closed:
                raise ProgramError("app-quit")
            current = self._programs.get(key)
            if current is not None:
                if current.available and not current.stopping:
                    if ref is not None and current.ref != ref:
                        self._host.log(
                            "Program kept its first connector settings", fields={"program": key}
                        )
                    # A pending idle stop must see this use.
                    self._activity(current)
                    return current
                # A lost program may not be reaped yet; its process key must be free.
                await self._reap(current)
                if self._programs.get(key) is current:
                    del self._programs[key]
            # Read before the restart backoff, so a changed program is reported every time.
            programs = (
                self._recorded(key)
                if role == "connector" and self.setup.programs is not None
                else None
            )
            failed = self._failed.get(key)
            loop = asyncio.get_running_loop()
            if failed is not None and loop.time() - failed < self.limits.restart_backoff:
                raise ProgramError("launch-failed", "The program failed to start; retrying later.")
            try:
                program = await self._start(key, role, command, ref, programs)
            except ProgramError:
                self._failed[key] = loop.time()
                raise
            self._failed.pop(key, None)
            self._programs[key] = program
            program._keepalive = asyncio.create_task(self._keep(program))
            self._keepalives.add(program._keepalive)
            program._keepalive.add_done_callback(self._keepalives.discard)
            self._activity(program)
            return program

    async def _start(
        self,
        key: str,
        role: Role,
        command: Command,
        ref: ConnectorRef | None,
        programs: Mapping[str, Path] | None,
    ) -> Program:
        scratch = self._host.scratch(key)
        environment = minimal_environment(scratch)
        isolated = self._isolation.isolate(command, environment, scratch)
        try:
            process = await self._host.launch(
                key, isolated.executable, isolated.args, cwd=scratch, env=environment
            )
        except Exception:
            self._host.log("Program launch failed", fields={"program": key})
            raise ProgramError("launch-failed") from None
        token = secrets.token_urlsafe(32)
        program = Program(self, key, role, process, token, ref)
        params: Object = {
            "protocol": {"major": PROTOCOL_MAJOR, "minor": PROTOCOL_MINOR},
            "token": token,
            "provider": self.setup.provider.id,
            "processScope": self.setup.provider.process_scope,
        }
        if ref is not None:
            params["connector"] = ref.wire()
        if programs:
            params["programs"] = {name: str(path) for name, path in sorted(programs.items())}
        try:
            reply = await program.channel.request(
                "initialize", params, self.limits.initialize_timeout
            )
            self._handshake(program, reply)
        except BaseException as error:
            program.stopping = True
            program.reason = error.code if isinstance(error, ProgramError) else "launch-failed"
            await self._reap(program)
            self._host.log(
                "Program handshake failed", fields={"program": key, "reason": program.reason}
            )
            if isinstance(error, ProgramError):
                raise
            if isinstance(error, Exception):
                raise ProgramError("launch-failed") from None
            raise
        program.available = True
        return program

    def _recorded(self, key: str) -> Mapping[str, Path]:
        """The recorded programs, or none when the records cannot be read.

        A ProgramError, such as a recorded program that changed, stops the start.
        """
        assert self.setup.programs is not None
        try:
            return self.setup.programs()
        except ProgramError:
            raise
        except Exception:
            self._host.log("Program records unavailable", fields={"program": key})
            return {}

    def _handshake(self, program: Program, reply: Object) -> None:
        version = _version(reply.get("protocol"))
        interfaces = reply.get("interfaces")
        capabilities = reply.get("capabilities")
        if (
            version is None
            or not isinstance(interfaces, list)
            or not all(isinstance(item, str) for item in interfaces)
            or not isinstance(capabilities, dict)
        ):
            raise ProgramError("launch-failed", "The program sent an invalid handshake.")
        offered: dict[str, tuple[int, int]] = {}
        for name, value in capabilities.items():
            capability = _version(value)
            if capability is None:
                raise ProgramError("launch-failed", "The program sent an invalid capability.")
            offered[name] = capability
        major, minor = version
        if major != PROTOCOL_MAJOR or minor > PROTOCOL_MINOR:
            raise ProgramError("update-needed")
        if program.role == "provider":
            if minor < self.setup.provider.min_minor:
                raise ProgramError("update-needed")
            if "provider" not in interfaces:
                raise ProgramError("launch-failed", "The program does not offer the provider.")
            for name, (wanted, _) in self.setup.provider.capabilities.items():
                if name not in offered or offered[name][0] != wanted:
                    raise ProgramError(
                        "launch-failed", "The program does not match its manifest capabilities."
                    )
        elif "session" not in interfaces:
            raise ProgramError("launch-failed", "The program does not offer sessions.")
        program.interfaces = frozenset(interfaces)
        program.capabilities = offered

    # Running

    async def _keep(self, program: Program) -> None:
        """Ping the program until it stops; fail its channel after too many missed pongs.

        Pings go straight to the channel, so they are neither activity nor work in
        flight, and an unused program still stops when idle.
        """
        loop = asyncio.get_running_loop()
        sequence = 0
        while True:
            await asyncio.sleep(self.limits.ping_interval)
            if not program.available or program.stopping:
                return
            sequence += 1
            ping_id = f"ping-{sequence}-{secrets.token_hex(4)}"
            sent_at = _timestamp(self._host.now())
            started = loop.time()
            try:
                result = await program.channel.request(
                    "ping",
                    {"pingId": ping_id, "sentAt": sent_at},
                    self.limits.ping_timeout,
                    abandon_on_timeout=True,
                )
                fresh = (
                    _fresh(result, ping_id, sent_at)
                    and loop.time() - started <= self.limits.ping_timeout
                )
            except (RequestExpired, RemoteError):
                fresh = False
            except (ChannelFailure, OversizeMessage):
                return
            if fresh:
                program.missed_pongs = 0
                program.last_pong = loop.time()
                continue
            program.missed_pongs += 1
            self._host.log(
                "Program missed a keepalive",
                fields={"program": program.key, "missed": program.missed_pongs},
            )
            if program.missed_pongs >= self.limits.ping_misses:
                self._host.log(
                    "Program stopped answering keepalives", fields={"program": program.key}
                )
                program.channel.fail("timeout")
                return

    def _stop_keeping(self, program: Program) -> None:
        task = program._keepalive
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _notification(self, program: Program, method: str, params: Object) -> None:
        handler = self._handlers.get(method)
        if handler is None:
            self._host.log(
                "Program notification dropped", fields={"program": program.key, "method": method}
            )
            return
        try:
            await handler(program, params)
        except ProtocolViolation:
            raise
        except Exception:
            self._host.log(
                "Program notification handler failed",
                fields={"program": program.key, "method": method},
            )

    def _busy(self, program: Program) -> bool:
        return program._in_flight > 0 or any(
            bound is program for bound, _ in self._bindings.values()
        )

    def _activity(self, program: Program) -> None:
        """Arm the idle timer when a program has no sessions and no requests in flight."""
        if self._programs.get(program.key) is not program:
            return
        timer = self._idle.pop(program.key, None)
        if timer is not None:
            timer.cancel()
        if self._closed or not program.available or program.stopping or self._busy(program):
            return
        loop = asyncio.get_running_loop()
        self._idle[program.key] = loop.call_later(
            self.limits.idle_timeout, self._idle_expired, program
        )

    def _idle_expired(self, program: Program) -> None:
        self._idle.pop(program.key, None)
        if self._programs.get(program.key) is program and not self._busy(program):
            task = asyncio.create_task(self._stop_idle(program))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _drop(self, program: Program) -> frozenset[str]:
        self._stop_keeping(program)
        if self._programs.get(program.key) is program:
            timer = self._idle.pop(program.key, None)
            if timer is not None:
                timer.cancel()
        sessions = frozenset(sid for sid, (bound, _) in self._bindings.items() if bound is program)
        for session_id in sessions:
            del self._bindings[session_id]
        return sessions

    async def _reap(self, program: Program) -> None:
        if program._reaped is None:
            program._reaped = asyncio.create_task(self._terminate(program))
        await asyncio.shield(program._reaped)

    async def _terminate(self, program: Program) -> None:
        await program.channel.close()
        try:
            await program.process.terminate_group()
        except Exception:
            self._host.log("Program could not be reaped", fields={"program": program.key})

    async def _lost(self, program: Program, failure: ChannelFailure) -> None:
        if program.stopping:
            return
        program.available = False
        program.reason = failure.reason
        sessions = self._drop(program)
        self._host.log(
            "Program stopped unexpectedly",
            fields={"program": program.key, "reason": failure.reason},
        )
        async with self._lock(program.key):
            await self._reap(program)
            if self._programs.get(program.key) is program:
                del self._programs[program.key]
        if not sessions:
            return
        for listener in list(self._listeners):
            try:
                await listener(sessions, failure.reason)
            except Exception:
                self._host.log("Program loss listener failed", fields={"program": program.key})

    # Stopping

    async def stop(self, program: Program) -> None:
        """Stop a program intentionally. Its sessions are unbound and not reported lost."""
        if program.stopping:
            await self._reap(program)
            return
        program.stopping = True
        self._drop(program)
        async with self._lock(program.key):
            await self._shut(program)

    async def _stop_idle(self, program: Program) -> None:
        """Stop an idle program unless it was used since its idle timer fired."""
        async with self._lock(program.key):
            if (
                self._programs.get(program.key) is not program
                or program.stopping
                or program.key in self._idle
                or self._busy(program)
            ):
                return
            program.stopping = True
            self._drop(program)
            await self._shut(program)

    async def _shut(self, program: Program) -> None:
        if program.available and program.channel.usable:
            try:
                await program.channel.request("shutdown", {}, self.limits.shutdown_timeout)
            except Exception:
                pass
        program.available = False
        program.reason = program.reason or "app-quit"
        await self._reap(program)
        if self._programs.get(program.key) is program:
            del self._programs[program.key]

    async def close(self) -> None:
        """Stop every program. Later starts raise app-quit."""
        self._closed = True
        for timer in self._idle.values():
            timer.cancel()
        self._idle.clear()
        await asyncio.gather(
            *(self.stop(program) for program in list(self._programs.values())),
            return_exceptions=True,
        )
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for task in self._keepalives:
            task.cancel()
        if self._keepalives:
            await asyncio.gather(*self._keepalives, return_exceptions=True)
