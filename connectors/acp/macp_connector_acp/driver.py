"""Managed sessions over an ACP v1 agent process."""

from __future__ import annotations

import asyncio
import os
import pwd
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from uuid import uuid4

from macpd.sessions.adapter import (
    AdapterError,
    Check,
    Delivery,
    EventSink,
    Host,
    OpenDelivery,
    Opened,
    ReasonCode,
    Recovered,
    Session,
    SessionSpec,
)

from ._acp_events import AcpIgnoredUpdate, AcpTurn, PermissionResult
from ._acp_rpc import Object, Rpc, RpcError, RpcId, StreamError
from .settings import (
    SCRATCH,
    VERSION,
    AcpSettings,
    AuthSettings,
    ToolVersion,
    is_program,
    program_name,
)

_SETUP_TIMEOUT = 30
_CANCEL_TIMEOUT = 15
_MAX_PERMISSIONS = 64
_MAX_NATIVE_ID = 512
_MAX_DETAIL = 512
_MAX_MODES = 64
_MAX_MODE_TEXT = 128
_MAX_MODE_DESCRIPTION = 1024
_ACCESS = {"execute": os.X_OK, "read": os.R_OK}


def _details(settings: AcpSettings) -> dict[ReasonCode, str]:
    label, tool, auth = settings.label, settings.tool, settings.auth
    sign_in = auth.sign_in_detail if auth is not None else None
    mismatch = auth.mismatch_detail if auth is not None else None
    return {
        "not-installed": f"A configured {label} launch component is missing or unusable.",
        "update-needed": f"The installed versions do not support the required {label} protocol.",
        "version-check-failed": f"The {tool} version check did not report a version.",
        "untested-version": (
            f"The installed {label} version has not been tested with MACP. "
            "Install a tested version."
        ),
        "sign-in-needed": sign_in or "Sign in to the agent tool, then try again.",
        "login-mismatch": mismatch
        or "The agent tool reported a credential that managed sessions cannot use.",
        "folder-missing": "The managed session folder is unavailable.",
        "unsupported": f"This session configuration is unavailable for managed {label}.",
        "launch-failed": f"The managed {label} session could not be started.",
        "agent-exited": f"The {label} program stopped unexpectedly.",
        "agent-refused": f"{tool} refused the request.",
        "stream-invalid": f"The managed {label} connection was lost or returned invalid data.",
        "native-missing": f"{tool} could not find the saved native session.",
        "model-unavailable": f"{tool} could not select the requested model.",
        "busy": f"This {label} session already has a turn in progress.",
        "timeout": f"{label} did not respond before the operation timed out.",
    }


class AcpError(AdapterError):
    def __init__(self, code: ReasonCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(self.detail)


Fail = Callable[[ReasonCode], AcpError]


@dataclass(frozen=True)
class Mode:
    id: str
    name: str
    description: str | None


@dataclass
class _Turn:
    delivery_id: str
    events: AcpTurn
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cancelling: bool = False
    responded: bool = False
    cancel_timer: asyncio.Task[None] | None = None


def _mapping(value: object) -> Object:
    return value if isinstance(value, dict) else {}


def _auth_reason(value: Object, auth: AuthSettings) -> ReasonCode | None:
    if value.get("kind") in auth.mismatch_kinds:
        return "login-mismatch"
    plan = value.get("plan")
    if (
        value.get("kind") == auth.accepted_kind
        and isinstance(plan, str)
        and auth.accepted_plans.fullmatch(plan)
    ):
        return None
    return "sign-in-needed"


def _status_reason(value: Object, auth: AuthSettings) -> ReasonCode | None:
    accounts = value.get("accounts")
    if not isinstance(accounts, list) or value.get("state") != "authenticated":
        return "sign-in-needed"
    active = [_mapping(account) for account in accounts if _mapping(account).get("active") is True]
    if len(active) != 1:
        return "sign-in-needed"
    return _auth_reason(_mapping(_mapping(active[0].get("_meta")).get(auth.meta_key)), auth)


def _rpc_reason(error: RpcError, *, load: bool = False) -> ReasonCode:
    if error.code == -32000:
        return "sign-in-needed"
    if load and error.code == -32002:
        return "native-missing"
    return "agent-refused"


def _environment(
    scratch: Path,
    extra: Mapping[str, str] | None = None,
    programs: Mapping[str, Path] | None = None,
) -> dict[str, str]:
    """The child's environment. ``{program:<name>}`` becomes that recorded program's path."""
    user = pwd.getpwuid(os.geteuid())
    environment = {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(scratch),
    }
    for name, value in (extra or {}).items():
        if value == SCRATCH:
            value = str(scratch)
        elif is_program(value):
            value = str((programs or {})[program_name(value)])
        environment[name] = value
    return environment


def _arguments(args: Sequence[str], programs: Mapping[str, Path]) -> list[str]:
    """Launch arguments with each ``{program:<name>}`` replaced by its recorded path."""
    return [str(programs[program_name(item)]) if is_program(item) else item for item in args]


def _usable(path: Path, access: int) -> bool:
    try:
        return path.is_absolute() and path.is_file() and os.access(path, access)
    except OSError:
        return False


def _effective_mode(settings: AcpSettings, level: str) -> str | None:
    """The ACP session mode a session at this permission level runs in, if any is pinned."""
    return settings.level_modes.get(level, settings.initial_mode)


def _setup_params(spec: SessionSpec, settings: AcpSettings) -> Object:
    # A level with a native mode replaces the pinned mode option, or adds one.
    level_mode = settings.level_modes.get(spec["permissions"])
    config = [
        {"configId": name, "value": level_mode if name == "mode" and level_mode else value}
        for name, value in settings.config_options
    ]
    if level_mode is not None and all(name != "mode" for name, _ in settings.config_options):
        config.append({"configId": "mode", "value": level_mode})
    if spec["model"] is not None:
        config.append({"configId": "model", "value": spec["model"]})
    params: Object = {"cwd": str(spec["folder"]), "mcpServers": []}
    if config:
        params["configOptions"] = config
    if settings.session_meta is not None:
        params["_meta"] = dict(settings.session_meta)
    return params


def _verify_config(
    reply: Object, requested_model: str | None, initial_mode: str | None, fail: Fail
) -> None:
    options = reply.get("configOptions") or []
    if not isinstance(options, list):
        raise fail("stream-invalid")
    current = {
        option.get("id"): option.get("currentValue")
        for option in options
        if isinstance(option, dict) and isinstance(option.get("id"), str)
    }
    if initial_mode is not None:
        mode = _mapping(reply.get("modes")).get("currentModeId")
        modes = [item for item in (mode, current.get("mode")) if item is not None]
        if not modes or any(item != initial_mode for item in modes):
            raise fail("unsupported")
    if requested_model is not None:
        model = _mapping(reply.get("models")).get("currentModelId")
        models = [item for item in (model, current.get("model")) if item is not None]
        if not models or any(item != requested_model for item in models):
            raise fail("model-unavailable")


def _text(value: object, limit: int) -> str | None:
    return value if isinstance(value, str) and 1 <= len(value) <= limit else None


def _modes(reply: Object) -> tuple[tuple[Mode, ...], str | None]:
    """Read the agent's modes from a session/new or session/load reply. Never raises."""
    modes = _mapping(reply.get("modes"))
    available = modes.get("availableModes")
    listed: list[Mode] = []
    for entry in available if isinstance(available, list) else []:
        item = _mapping(entry)
        mode_id = _text(item.get("id"), _MAX_MODE_TEXT)
        name = _text(item.get("name"), _MAX_MODE_TEXT)
        if mode_id is None or name is None:
            continue
        listed.append(Mode(mode_id, name, _text(item.get("description"), _MAX_MODE_DESCRIPTION)))
        if len(listed) == _MAX_MODES:
            break
    return tuple(listed), _text(modes.get("currentModeId"), _MAX_MODE_TEXT)


@dataclass
class _Permission:
    tool_call_id: str | None
    choice: asyncio.Future[PermissionResult]
    task: asyncio.Task[None]


class _Connection:
    def __init__(self, host: Host, settings: AcpSettings, fail: Fail) -> None:
        self.host = host
        self.settings = settings
        self.fail = fail
        self.rpc: Rpc
        self.native_id: str | None = None
        self.can_load = False
        self.turn: _Turn | None = None
        self.service_enabled = False
        self.permissions: dict[RpcId, _Permission] = {}
        self.closing = False
        self.auth_failure: ReasonCode | None = None
        self.cancel_expired = False
        self.modes: tuple[Mode, ...] = ()
        self.current_mode: str | None = None
        # The mode the owner chose. Changes away from it end the connection.
        self.expected_mode = settings.initial_mode
        self.pending_mode: str | None = None
        self.mode_lock = asyncio.Lock()

    async def failed(self) -> None:
        if not self.closing and not self.auth_failure:
            self.host.log(f"{self.settings.label} stream closed unexpectedly", fields={})
            if self.rpc.eof:
                try:
                    status = await asyncio.wait_for(self.rpc.process.wait(), 1)
                except Exception:
                    pass
                else:
                    self.host.log(
                        f"{self.settings.label} program exited", fields={"exitStatus": status}
                    )
        if turn := self.turn:
            try:
                await self._end_lost_turn(turn)
            finally:
                self._settle(turn)

    async def _end_lost_turn(self, turn: _Turn) -> None:
        if self.cancel_expired and self.auth_failure is None and not self.rpc.reap_failed:
            await turn.events.end("interrupted", reason="interrupted")
        else:
            await turn.events.end("failed", reason=self.auth_failure or self._lost_reason())

    def _lost_reason(self) -> ReasonCode:
        return "agent-exited" if self.rpc.eof and not self.closing else "stream-invalid"

    def _settle(self, turn: _Turn) -> None:
        if turn.cancel_timer is not None:
            turn.cancel_timer.cancel()
        turn.events.withdraw()
        for permission in self.permissions.values():
            permission.task.cancel()
        self.permissions.clear()
        self.turn = None
        turn.settled.set()

    async def _auth_changed(self, reason: ReasonCode | None) -> None:
        if reason:
            self.auth_failure = reason
            if turn := self.turn:
                await self._send_cancel(turn)

    async def incoming(self, method: str, params: Object, request_id: RpcId | None) -> None:
        if request_id is not None:
            if method == "session/request_permission":
                await self._permission(params, request_id)
            else:
                await self.rpc.refuse(request_id)
            return
        auth = self.settings.auth
        if auth is not None and method == auth.status_update:
            await self._auth_changed(_status_reason(params, auth))
            return
        if auth is not None and method == auth.kind_update:
            status = _mapping(params.get("authStatus"))
            await self._auth_changed(
                _auth_reason(
                    {
                        "kind": status.get("kind"),
                        "plan": _mapping(status.get("account")).get("plan"),
                    },
                    auth,
                )
            )
            return
        if method == "$/cancel_request":
            target = params.get("requestId")
            if type(target) in (int, str) and target in self.permissions:
                permission = self.permissions.pop(target)
                permission.choice.cancel()
                permission.task.cancel()
                if self.turn is not None and permission.tool_call_id is not None:
                    await self.turn.events.permission_withdrawn(permission.tool_call_id)
            return
        # No delivery is active during setup or while replaying session/load.
        if (
            method != "session/update"
            or self.native_id is None
            or params.get("sessionId") != self.native_id
        ):
            return
        update = _mapping(params.get("update"))
        update_type = update.get("sessionUpdate")
        if update_type == "current_mode_update":
            self._mode_changed(update.get("currentModeId"))
        if update_type == "config_option_update":
            options = update.get("configOptions")
            for option in options if isinstance(options, list) else []:
                if _mapping(option).get("id") == "mode":
                    self._mode_changed(_mapping(option).get("currentValue"))
        if self.turn is not None and self.auth_failure is None:
            try:
                await self.turn.events.update(params)
            except AcpIgnoredUpdate:
                # The kind is peer content, so the log does not name it.
                self.host.log(f"{self.settings.label} sent an unknown update kind", fields={})

    def _mode_changed(self, value: object) -> None:
        expected, pending = self.expected_mode, self.pending_mode
        if expected is not None and value != expected and (pending is None or value != pending):
            raise StreamError("Unexpected ACP permission mode.")
        if (mode := _text(value, _MAX_MODE_TEXT)) is not None:
            self.current_mode = mode

    async def set_mode(self, mode_id: str, *, level: bool = False) -> str:
        """Switch to a listed mode. A Modes call may not pick a mode a permission level owns;
        a level switch is not limited to the selectable modes."""
        async with self.mode_lock:
            # Compared under the lock, so a level switch queued behind a pending one
            # sees the mode that switch lands in.
            if level and mode_id == self.current_mode:
                return mode_id
            selectable = self.settings.selectable_modes
            if mode_id not in {mode.id for mode in self.modes} or (
                not level
                and (
                    (selectable is not None and mode_id not in selectable)
                    or mode_id in self.settings.level_modes.values()
                )
            ):
                raise self.fail("unsupported")
            if self.rpc.dead or self.closing:
                raise self.fail("stream-invalid")
            self.pending_mode = mode_id
            try:
                await self.request(
                    "session/set_mode", {"sessionId": self.native_id, "modeId": mode_id}
                )
            except RpcError:
                raise self.fail("unsupported") from None
            finally:
                self.pending_mode = None
            self.current_mode = mode_id
            if level or self.expected_mode is not None:
                self.expected_mode = mode_id
            return mode_id

    async def _permission(self, params: Object, request_id: RpcId) -> None:
        turn = self.turn
        if (
            turn is None
            or turn.cancelling
            or params.get("sessionId") != self.native_id
            or self.auth_failure is not None
        ):
            await self.rpc.reply(request_id, {"outcome": {"outcome": "cancelled"}})
            return
        if request_id in self.permissions or len(self.permissions) >= _MAX_PERMISSIONS:
            raise StreamError("Invalid pending ACP permission requests.")

        async def cancel() -> None:
            await self._send_cancel(turn)

        choice = await turn.events.permission(params, cancel)
        call_id = _mapping(params.get("toolCall")).get("toolCallId")
        tool_call_id = call_id if isinstance(call_id, str) else None
        task = asyncio.create_task(self._reply_permission(turn, request_id, tool_call_id, choice))
        self.permissions[request_id] = _Permission(tool_call_id, choice, task)
        task.add_done_callback(lambda done: self._permission_done(request_id, done))

    def _permission_done(self, request_id: RpcId, task: asyncio.Task[None]) -> None:
        current = self.permissions.get(request_id)
        if current is not None and current.task is task:
            del self.permissions[request_id]
        if not task.cancelled() and task.exception() is not None:
            self.rpc.abort()

    async def _reply_permission(
        self,
        turn: _Turn,
        request_id: RpcId,
        tool_call_id: str | None,
        choice: asyncio.Future[PermissionResult],
    ) -> None:
        result = await choice

        def claim() -> bool:
            if self.turn is not turn or request_id not in self.permissions:
                return False
            if result["outcome"]["outcome"] != "cancelled" and (
                turn.cancelling or turn.responded or self.auth_failure is not None
            ):
                return False
            del self.permissions[request_id]
            option = dict(result["outcome"]).get("optionId")
            if tool_call_id is not None and isinstance(option, str):
                turn.events.service_approval_pending(tool_call_id, option)
            return True

        await self.rpc.reply(request_id, dict(result), guard=claim)

    async def _withdraw_permissions(self, turn: _Turn) -> None:
        turn.events.withdraw()
        # A terminal prompt response does not answer the peer's permission RPCs.
        # Only requests whose reply has not started remain in this map.
        pending = tuple(self.permissions.items())
        self.permissions.clear()
        for request_id, permission in pending:
            permission.task.cancel()
            await self.rpc.reply(request_id, {"outcome": {"outcome": "cancelled"}})

    async def _send_cancel(self, turn: _Turn) -> bool:
        async with turn.cancel_lock:
            if self.turn is not turn or turn.responded:
                return False
            if not turn.cancelling:
                turn.cancelling = True
                turn.events.withdraw()
                turn.cancel_timer = asyncio.create_task(self._cancel_watchdog(turn))
                await self.rpc.notify("session/cancel", {"sessionId": self.native_id})
            return True

    async def _cancel_watchdog(self, turn: _Turn) -> None:
        try:
            await asyncio.wait_for(turn.settled.wait(), _CANCEL_TIMEOUT)
        except asyncio.TimeoutError:
            if self.turn is not turn:
                return
            self.cancel_expired = True
            try:
                await self.close()
            except AcpError:
                self.host.log(f"{self.settings.label} child cleanup failed", fields={})

    async def interrupt(self, delivery_id: str) -> bool:
        turn = self.turn
        if turn is None or turn.delivery_id != delivery_id or self.rpc.dead:
            return False
        try:
            if not await self._send_cancel(turn):
                return False
            await turn.settled.wait()
        except StreamError:
            return False
        return True

    async def prompt(self, turn: _Turn, text: str) -> None:
        async def response(result: Object | None, error: RpcError | None) -> None:
            if self.turn is not turn:
                return
            turn.responded = True
            unfinished_tool = turn.events.has_unfinished_service_tool
            if self.cancel_expired or self.auth_failure or unfinished_tool:
                if unfinished_tool:
                    # A permitted guide call that the agent reported failed, or never
                    # finished, may still be unread in the MCP child. Reaping fences it
                    # from the next turn. The turn itself keeps the agent's outcome.
                    self.host.log(
                        f"{self.settings.label} turn ended with an unconfirmed service call",
                        fields={},
                    )
                self.closing = True
                await self.rpc.stop_process()
            else:
                await self._withdraw_permissions(turn)
            if self.cancel_expired or self.rpc.reap_failed:
                await self._end_lost_turn(turn)
            elif self.auth_failure:
                await turn.events.end("failed", reason=self.auth_failure)
            elif error is not None:
                await turn.events.end("failed", reason=_rpc_reason(error))
            else:
                assert result is not None
                await turn.events.finish(result)
            self._settle(turn)

        self.turn = turn
        try:
            await self.rpc.issue(
                "session/prompt",
                {"sessionId": self.native_id, "prompt": [{"type": "text", "text": text}]},
                response,
            )
        except BaseException:
            if self.turn is turn:
                self._settle(turn)
            if self.rpc.dead:
                await self.close()
            raise

    async def request(self, method: str, params: Object) -> Object:
        try:
            return await self.rpc.request(method, params, _SETUP_TIMEOUT)
        except StreamError:
            raise self.fail(self._lost_reason()) from None
        except asyncio.TimeoutError:
            raise self.fail("timeout") from None

    async def authorize(self) -> None:
        auth = self.settings.auth
        if auth is None:
            return
        status = await self.request(auth.method, {})
        reason = self.auth_failure or _status_reason(status, auth)
        if reason is not None:
            raise self.fail(reason)

    async def close(self) -> None:
        self.closing = True
        try:
            await self.rpc.close()
        except Exception:
            raise self.fail("launch-failed") from None


@dataclass
class _Preparation:
    delivery_id: str
    task: asyncio.Task[_Connection]
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False

    async def cancel(self) -> None:
        if not self.cancelled:
            self.cancelled = True
            self.task.cancel()
        await self.settled.wait()


class AcpDriver:
    def __init__(self, host: Host, settings: AcpSettings) -> None:
        self.host = host
        self.settings = settings
        self._details = _details(settings)
        self._sessions: dict[str, _Connection] = {}
        self._preparing: dict[str, _Preparation] = {}
        self._validated_cli: tuple[tuple[int, int, int, int], str] | None = None

    def _fail(self, code: ReasonCode) -> AcpError:
        return AcpError(code, self._details[code])

    def _refused(self, error: RpcError, *, load: bool = False) -> AcpError:
        """The failure for a refused request. An unspecific refusal names its error number."""
        code = _rpc_reason(error, load=load)
        detail = self._details[code]
        if code == "agent-refused":
            numbered = f"{detail.removesuffix('.')} (error {error.code})."
            detail = numbered if len(numbered) <= _MAX_DETAIL else detail
        return AcpError(code, detail)

    def _resolve(self, name: str) -> Path | None:
        """An absolute program as given, or a bare name's recorded path. Never searches PATH."""
        if PurePath(name).is_absolute():
            return Path(name)
        return self.settings.programs.get(name)

    def _program(self) -> Path | None:
        if not self.settings.command:
            return None
        return self._resolve(self.settings.command[0])

    def _missing(self) -> tuple[str, ...]:
        program = self._program()
        requires = self.settings.requires
        names = []
        # A requirement naming the launch executable reports it under that name.
        named = self.settings.command and not PurePath(self.settings.command[0]).is_absolute()
        if (
            not named
            and not any(Path(item.path) == program for item in requires)
            and (program is None or not _usable(program, os.X_OK))
        ):
            names.append("command")
        for name in self.settings.references():
            path = self._resolve(name)
            if path is None or not _usable(path, os.X_OK):
                names.append(name)
        for item in requires:
            path = Path(item.path)
            access = _ACCESS[item.access] | (os.X_OK if path == program else 0)
            if not _usable(path, access):
                names.append(item.name)
        return tuple(names)

    def _native_id(self, value: str) -> bool:
        if not 1 <= len(value) <= _MAX_NATIVE_ID:
            return False
        pattern = self.settings.native_id_pattern
        if pattern is not None:
            return pattern.fullmatch(value) is not None
        return not any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)

    async def _version(self) -> str | None:
        probe = self.settings.tool_version
        if probe is None:
            return None
        program = self._resolve(probe.command[0])
        if program is None:
            raise self._fail("not-installed")
        try:
            info = program.stat()
            key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if self._validated_cli is not None and self._validated_cli[0] == key:
                return self._validated_cli[1]
            version = await self._probe_version(probe, program)
        except AdapterError:
            raise
        except asyncio.TimeoutError:
            raise self._fail("timeout") from None
        except (OSError, RuntimeError, ValueError, KeyError):
            usable = _usable(program, os.X_OK)
            raise self._fail("version-check-failed" if usable else "not-installed") from None
        self._validated_cli = (key, version)
        return version

    async def _probe_version(self, probe: ToolVersion, program: Path) -> str:
        sid = f"acp-version-{uuid4()}"
        scratch = self.host.scratch(sid)
        child = await self.host.launch(
            sid,
            program,
            _arguments(probe.command[1:], self.settings.programs),
            cwd=scratch,
            env=_environment(scratch, probe.environment, self.settings.programs),
        )

        async def read_version() -> str:
            output = bytearray()
            while chunk := await child.read_stdout(256):
                output.extend(chunk)
                if len(output) > 256:
                    raise self._fail("version-check-failed")
            try:
                match = probe.pattern.fullmatch(output.decode("ascii"))
            except UnicodeDecodeError:
                match = None
            if await child.wait() != 0 or match is None:
                raise self._fail("version-check-failed")
            version = match[1]
            if not isinstance(version, str) or VERSION.fullmatch(version) is None:
                raise self._fail("version-check-failed")
            release = tuple(int(part) for part in version.split("."))
            if probe.minimum is not None and release < probe.minimum:
                raise self._fail("update-needed")
            return version

        async def drain() -> None:
            while await child.read_stderr(65536):
                pass

        stderr = asyncio.create_task(drain())
        try:
            return await asyncio.wait_for(read_version(), _SETUP_TIMEOUT)
        finally:
            try:
                await asyncio.wait_for(child.terminate_group(), 11)
            finally:
                stderr.cancel()
                await asyncio.gather(stderr, return_exceptions=True)

    def _agent_version(self, version: object) -> None:
        """Refuse an agent outside its tested range: older needs an update, newer is untested."""
        expected = self.settings.agent_version
        if isinstance(expected, str):
            if version != expected:
                raise self._fail("update-needed")
            return
        if expected is None:
            return
        if not isinstance(version, str) or VERSION.fullmatch(version) is None:
            raise self._fail("untested-version")
        major, minor, patch = (int(part) for part in version.split("."))
        if (major, minor, patch) < expected.minimum:
            raise self._fail("update-needed")
        if (major, minor, patch) > expected.maximum:
            raise self._fail("untested-version")

    async def _connect(self, sid: str, cwd: Path | None = None) -> _Connection:
        connection = _Connection(self.host, self.settings, self._fail)
        program = self._program()
        if program is None:
            raise self._fail("not-installed")
        try:
            scratch = self.host.scratch(sid)
            process = await self.host.launch(
                sid,
                program,
                _arguments(self.settings.command[1:], self.settings.programs),
                cwd=cwd if cwd is not None else scratch,
                env=_environment(scratch, self.settings.environment, self.settings.programs),
            )
        except AdapterError:
            raise
        except (OSError, RuntimeError, ValueError, KeyError):
            # A program removed or made unusable after the check is not installed.
            usable = _usable(program, os.X_OK)
            raise self._fail("launch-failed" if usable else "not-installed") from None
        connection.rpc = Rpc(process, connection.incoming, connection.failed)
        try:
            hello = await connection.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                        **self.settings.client_capabilities,
                    },
                },
            )
            if type(hello.get("protocolVersion")) is not int or hello["protocolVersion"] != 1:
                raise self._fail("update-needed")
            self._agent_version(_mapping(hello.get("agentInfo")).get("version"))
            connection.can_load = (
                _mapping(hello.get("agentCapabilities")).get("loadSession") is True
            )
            await connection.authorize()
            return connection
        except BaseException as error:
            await connection.close()
            if isinstance(error, RpcError):
                raise self._refused(error) from None
            raise

    async def check(self) -> Check:
        version = None
        missing = self._missing()
        reason: ReasonCode | None = None
        if missing:
            reason = "not-installed"
        else:
            try:
                version = await self._version()
                connection = await self._connect(f"acp-check-{uuid4()}")
                await connection.close()
            except AdapterError as error:
                reason = error.code
            except asyncio.TimeoutError:
                reason = "timeout"
            except (OSError, RuntimeError, ValueError, KeyError):
                reason = "launch-failed"
        label, auth = self.settings.label, self.settings.auth
        detail = self._details.get(reason) if reason else None
        if missing:
            listed = f"Missing or unusable {label} launch components ({', '.join(missing)})."
            # The schema caps detail at 512 characters; missing still names every component.
            detail = listed if len(listed) <= _MAX_DETAIL else self._details["not-installed"]
        return {
            "state": "blocked" if reason else "ready",
            "tool_version": version,
            "login": auth.login if reason is None and auth is not None else None,
            "missing": missing,
            "reason": reason,
            "detail": detail,
        }

    async def _setup(self, spec: SessionSpec, native_id: str | None = None) -> _Connection:
        if self._missing():
            raise self._fail("not-installed")
        if spec["profile"] != "neutral":
            raise self._fail("unsupported")
        if not spec["folder"].is_absolute() or not spec["folder"].is_dir():
            raise self._fail("folder-missing")
        if native_id is not None and not self._native_id(native_id):
            raise self._fail("native-missing")
        await self._version()
        sid = spec["id"]
        connection = await self._connect(sid, spec["folder"])
        mode = _effective_mode(self.settings, spec["permissions"])
        connection.expected_mode = mode
        try:
            params = _setup_params(spec, self.settings)
            # The credential is carried only in this ACP stdio MCP descriptor.
            server = self.host.agent_ops_server(sid)
            params["mcpServers"] = [
                {
                    "name": server["name"],
                    "command": str(server["command"]),
                    "args": list(server["args"]),
                    "env": [
                        {"name": name, "value": value} for name, value in server["env"].items()
                    ],
                }
            ]
            connection.service_enabled = server["name"] == "macp"
            method = "session/new"
            if native_id is not None:
                if not connection.can_load:
                    raise self._fail("update-needed")
                method = "session/load"
                params["sessionId"] = native_id
            reply = await connection.request(method, params)
            identifier = reply.get("sessionId", native_id)
            if (
                not isinstance(identifier, str)
                or not self._native_id(identifier)
                or (native_id is not None and native_id != identifier)
            ):
                raise self._fail("stream-invalid")
            _verify_config(reply, spec["model"], mode, self._fail)
            connection.modes, connection.current_mode = _modes(reply)
            await connection.authorize()
            connection.native_id = identifier
            return connection
        except BaseException as error:
            await connection.close()
            if isinstance(error, RpcError):
                if spec["model"] is not None and error.code == -32602:
                    raise self._fail("model-unavailable") from None
                raise self._refused(error, load=native_id is not None) from None
            if isinstance(error, (OSError, RuntimeError, ValueError, KeyError)):
                raise self._fail("launch-failed") from None
            raise

    async def open(self, spec: SessionSpec) -> Opened:
        sid = spec["id"]
        if sid in self._sessions:
            raise self._fail("busy")
        connection = await self._setup(spec)
        assert connection.native_id is not None
        self._sessions[sid] = connection
        return {"native_id": connection.native_id, "state": "ready"}

    async def deliver(self, session: Session, delivery: Delivery, sink: EventSink) -> None:
        spec = session["spec"]
        connection = self._sessions.get(spec["id"])
        if connection is None or connection.native_id != session["native_id"]:
            raise self._fail("native-missing")
        sid = spec["id"]
        if connection.turn is not None or sid in self._preparing:
            raise self._fail("busy")
        turn = _Turn(
            delivery["id"],
            AcpTurn(
                delivery,
                sink,
                self.host.now,
                service_enabled=connection.service_enabled,
                settings=self.settings,
                folder=spec["folder"],
            ),
        )
        if connection.rpc.dead or connection.closing:
            replacement = await self._resume_delivery(session, connection, turn)
            if replacement is None:
                return
            connection = replacement
        if connection.auth_failure:
            raise self._fail(connection.auth_failure)
        # A session whose level has a native mode runs each turn in it.
        level_mode = self.settings.level_modes.get(spec["permissions"])
        if level_mode is not None and level_mode != connection.current_mode:
            await connection.set_mode(level_mode, level=True)
        try:
            await connection.prompt(turn, delivery["prompt"])
        except StreamError:
            raise self._fail("stream-invalid") from None

    async def _resume_delivery(
        self,
        session: Session,
        previous: _Connection,
        turn: _Turn,
    ) -> _Connection | None:
        spec = session["spec"]
        sid = spec["id"]

        async def resume() -> _Connection:
            await previous.close()
            return await self._setup(spec, session["native_id"])

        preparation = _Preparation(turn.delivery_id, asyncio.create_task(resume()))
        self._preparing[sid] = preparation
        try:
            try:
                replacement = await preparation.task
            except asyncio.CancelledError:
                if not preparation.cancelled:
                    raise
            else:
                if not preparation.cancelled:
                    self._sessions[sid] = replacement
                    return replacement
                await replacement.close()
            await turn.events.end("interrupted", reason="interrupted")
            return None
        finally:
            self._preparing.pop(sid)
            preparation.settled.set()

    def _connection(self, session_id: str) -> _Connection:
        connection = self._sessions.get(session_id)
        if connection is None:
            raise self._fail("native-missing")
        return connection

    def liveness(self, session_id: str) -> str:
        """Whether the session's agent connection still works, from local state only.

        Sends nothing to the agent, so a check starts no turn and spends nothing.
        """
        if session_id in self._preparing:
            return "alive"
        connection = self._sessions.get(session_id)
        if connection is None or connection.closing or connection.rpc.dead:
            return "gone"
        return "alive"

    async def modes(self, session_id: str) -> tuple[tuple[Mode, ...], str | None]:
        """The session's modes and its current mode, as last reported by the agent."""
        connection = self._connection(session_id)
        return connection.modes, connection.current_mode

    async def set_mode(self, session_id: str, mode_id: str) -> str:
        """Switch the session to one of its listed modes and return the current mode."""
        return await self._connection(session_id).set_mode(mode_id)

    async def set_permissions(self, session: Session, permissions: str) -> None:
        """Switch a live session to the new level's mode. Without a connection the next
        open or delivery applies it."""
        connection = self._sessions.get(session["spec"]["id"])
        mode = _effective_mode(self.settings, permissions)
        if connection is None or mode is None:
            return
        await connection.set_mode(mode, level=True)

    async def interrupt(self, session: Session, delivery_id: str) -> bool:
        sid = session["spec"]["id"]
        preparation = self._preparing.get(sid)
        if preparation is not None and preparation.delivery_id == delivery_id:
            await preparation.cancel()
            return True
        connection = self._sessions.get(sid)
        return False if connection is None else await connection.interrupt(delivery_id)

    async def recover(
        self,
        session: Session,
        open_deliveries: Sequence[OpenDelivery],
        sink: EventSink,
    ) -> Recovered:
        # The manager applies its journal and marks interrupted work separately.
        await self.close(session)
        spec = session["spec"]
        try:
            connection = await self._setup(spec, session["native_id"])
        except AcpError as error:
            if error.code != "native-missing" or session["has_completed_turn"]:
                raise
            connection = await self._setup(spec)
        assert connection.native_id is not None
        self._sessions[spec["id"]] = connection
        return {"native_id": connection.native_id, "state": "ready"}

    async def close(self, session: Session, *, forget: bool = False) -> None:
        sid = session["spec"]["id"]
        preparation = self._preparing.get(sid)
        if preparation is not None:
            await preparation.cancel()
        connection = self._sessions.get(sid)
        if connection is not None:
            await connection.close()
            if self._sessions.get(sid) is connection:
                self._sessions.pop(sid)

    async def close_all(self) -> None:
        """Cancel every preparation and close every connection, then report one failure."""
        preparations = tuple(self._preparing.values())
        await asyncio.gather(*(item.cancel() for item in preparations), return_exceptions=True)
        connections = tuple(self._sessions.values())
        self._sessions.clear()
        results = await asyncio.gather(
            *(connection.close() for connection in connections), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
