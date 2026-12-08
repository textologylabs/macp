"""Managed Claude Code sessions over the pinned Claude ACP v1 adapter."""

from __future__ import annotations

import asyncio
import os
import pwd
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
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

from ._acp_events import AcpTurn, PermissionResult
from ._acp_rpc import Object, Rpc, RpcError, RpcId, StreamError

_ADAPTER_VERSION = "0.109.0"
_SETUP_TIMEOUT = 30
_CANCEL_TIMEOUT = 15
_MAX_PERMISSIONS = 64
_VERSION = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}"
_NATIVE_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
_PAID_PLAN = re.compile(r"(?:claude[ _-])?(?:pro|max|ultra|team|enterprise)", re.I)
_DETAILS: dict[ReasonCode, str] = {
    "not-installed": "A configured Claude ACP launch component is missing or unusable.",
    "update-needed": "The installed versions do not support the required Claude ACP protocol.",
    "sign-in-needed": "Sign in to a paid Claude subscription in Claude Code.",
    "login-mismatch": "Claude Code reported a credential other than a paid Claude subscription.",
    "folder-missing": "The managed session folder is unavailable.",
    "unsupported": "This session configuration is unavailable for managed Claude ACP.",
    "launch-failed": "The managed Claude ACP session could not be started.",
    "stream-invalid": "The managed Claude ACP connection was lost or returned invalid data.",
    "native-missing": "Claude Code could not find the saved native session.",
    "model-unavailable": "Claude Code could not select the requested model.",
    "busy": "This Claude ACP session already has a turn in progress.",
    "timeout": "Claude ACP did not respond before the operation timed out.",
}


class AcpError(AdapterError):
    def __init__(self, code: ReasonCode) -> None:
        self.code = code
        self.detail = _DETAILS[code]
        super().__init__(self.detail)


@dataclass(frozen=True)
class AcpLaunch:
    node: Path
    entry: Path
    claude: Path
    persist_session: bool = True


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


def _auth_reason(value: Object) -> ReasonCode | None:
    if value.get("kind") in ("gateway", "api_key", "external"):
        return "login-mismatch"
    plan = value.get("plan")
    if value.get("kind") == "account" and isinstance(plan, str) and _PAID_PLAN.fullmatch(plan):
        return None
    return "sign-in-needed"


def _status_reason(value: Object) -> ReasonCode | None:
    accounts = value.get("accounts")
    if not isinstance(accounts, list) or value.get("state") != "authenticated":
        return "sign-in-needed"
    active = [_mapping(account) for account in accounts if _mapping(account).get("active") is True]
    if len(active) != 1:
        return "sign-in-needed"
    return _auth_reason(_mapping(_mapping(active[0].get("_meta")).get("claudeCode")))


def _rpc_reason(error: RpcError, *, load: bool = False) -> ReasonCode:
    if error.code == -32000:
        return "sign-in-needed"
    if load and error.code == -32002:
        return "native-missing"
    return "launch-failed"


def _environment(scratch: Path) -> dict[str, str]:
    user = pwd.getpwuid(os.geteuid())
    return {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(scratch),
        "CLAUDE_CODE_TMPDIR": str(scratch),
    }


def _setup_params(spec: SessionSpec, *, persist_session: bool) -> Object:
    config = [{"configId": "mode", "value": "default"}]
    if spec["model"] is not None:
        config.append({"configId": "model", "value": spec["model"]})
    return {
        "cwd": str(spec["folder"]),
        "mcpServers": [],
        "configOptions": config,
        "_meta": {
            "claudeCode": {
                "options": {
                    "settingSources": [],
                    "strictMcpConfig": True,
                    "settings": {"disableAllHooks": True},
                    "persistSession": persist_session,
                    "allowDangerouslySkipPermissions": False,
                    # MCP credentials belong in SDK initialization, never in argv.
                    "mcpServersDelivery": "initialize",
                    "settingsDelivery": "initialize",
                    "promptSuggestions": False,
                },
            },
        },
    }


def _verify_config(reply: Object, requested_model: str | None) -> None:
    options = reply.get("configOptions") or []
    if not isinstance(options, list):
        raise AcpError("stream-invalid")
    current = {
        option.get("id"): option.get("currentValue")
        for option in options
        if isinstance(option, dict) and isinstance(option.get("id"), str)
    }
    mode = _mapping(reply.get("modes")).get("currentModeId")
    modes = [item for item in (mode, current.get("mode")) if item is not None]
    if not modes or any(item != "default" for item in modes):
        raise AcpError("unsupported")
    if requested_model is not None:
        model = _mapping(reply.get("models")).get("currentModelId")
        models = [item for item in (model, current.get("model")) if item is not None]
        if not models or any(item != requested_model for item in models):
            raise AcpError("model-unavailable")


@dataclass
class _Permission:
    tool_call_id: str | None
    choice: asyncio.Future[PermissionResult]
    task: asyncio.Task[None]


class _Connection:
    def __init__(self, host: Host) -> None:
        self.host = host
        self.rpc: Rpc
        self.native_id: str | None = None
        self.can_load = False
        self.turn: _Turn | None = None
        self.service_enabled = False
        self.permissions: dict[RpcId, _Permission] = {}
        self.closing = False
        self.auth_failure: ReasonCode | None = None
        self.cancel_expired = False

    async def failed(self) -> None:
        if not self.closing and not self.auth_failure:
            self.host.log("Claude ACP stream closed unexpectedly", fields={})
        if turn := self.turn:
            try:
                await self._end_lost_turn(turn)
            finally:
                self._settle(turn)

    async def _end_lost_turn(self, turn: _Turn) -> None:
        if self.cancel_expired and self.auth_failure is None and not self.rpc.reap_failed:
            await turn.events.end("interrupted", reason="interrupted")
        else:
            await turn.events.end("failed", reason=self.auth_failure or "stream-invalid")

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
        if method == "auth/status_update":
            await self._auth_changed(_status_reason(params))
            return
        if method == "_auth/status_update":
            status = _mapping(params.get("authStatus"))
            await self._auth_changed(
                _auth_reason(
                    {
                        "kind": status.get("kind"),
                        "plan": _mapping(status.get("account")).get("plan"),
                    }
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
        if update_type == "current_mode_update" and update.get("currentModeId") != "default":
            raise StreamError("Unexpected Claude ACP permission mode.")
        if update_type == "config_option_update":
            options = update.get("configOptions")
            if isinstance(options, list) and any(
                _mapping(option).get("id") == "mode"
                and _mapping(option).get("currentValue") != "default"
                for option in options
            ):
                raise StreamError("Unexpected Claude ACP permission mode.")
        if self.turn is not None and self.auth_failure is None:
            await self.turn.events.update(params)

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
                self.host.log("Claude ACP child cleanup failed", fields={})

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
                if unfinished_tool and result.get("stopReason") == "end_turn":
                    await turn.events.end("failed", reason="stream-invalid")
                else:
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
            raise AcpError("stream-invalid") from None
        except asyncio.TimeoutError:
            raise AcpError("timeout") from None

    async def authorize(self) -> None:
        status = await self.request("auth/status", {})
        reason = self.auth_failure or _status_reason(status)
        if reason is not None:
            raise AcpError(reason)

    async def close(self) -> None:
        self.closing = True
        try:
            await self.rpc.close()
        except Exception:
            raise AcpError("launch-failed") from None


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
    def __init__(self, host: Host, config: AcpLaunch) -> None:
        self.host = host
        self.config = config
        self._sessions: dict[str, _Connection] = {}
        self._preparing: dict[str, _Preparation] = {}
        self._validated_cli: tuple[tuple[int, int, int, int], str] | None = None

    def _missing(self) -> tuple[str, ...]:
        names = []
        for name, path, access in (
            ("node", self.config.node, os.X_OK),
            ("adapter", self.config.entry, os.R_OK),
            ("claude", self.config.claude, os.X_OK),
        ):
            try:
                available = path.is_absolute() and path.is_file() and os.access(path, access)
            except OSError:
                available = False
            if not available:
                names.append(name)
        return tuple(names)

    async def _version(self) -> str:
        try:
            info = self.config.claude.stat()
            key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if self._validated_cli is not None and self._validated_cli[0] == key:
                return self._validated_cli[1]
            version = await self._probe_version()
        except AdapterError:
            raise
        except asyncio.TimeoutError:
            raise AcpError("timeout") from None
        except (OSError, RuntimeError, ValueError, KeyError):
            raise AcpError("launch-failed") from None
        self._validated_cli = (key, version)
        return version

    async def _probe_version(self) -> str:
        sid = f"acp-version-{uuid4()}"
        scratch = self.host.scratch(sid)
        child = await self.host.launch(
            sid,
            self.config.claude,
            ("--version",),
            cwd=scratch,
            env=_environment(scratch),
        )

        async def read_version() -> str:
            output = bytearray()
            while chunk := await child.read_stdout(256):
                output.extend(chunk)
                if len(output) > 256:
                    raise AcpError("update-needed")
            match = re.fullmatch(
                rb"(" + _VERSION.encode("ascii") + rb")(?: \(Claude Code\))?\s*", output
            )
            if await child.wait() != 0 or match is None:
                raise AcpError("update-needed")
            version = match[1].decode("ascii")
            # 2.1.323 rejects stdin delivery of the SDK initialization fields.
            if tuple(int(part) for part in version.split(".")) <= (2, 1, 323):
                raise AcpError("update-needed")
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

    async def _connect(self, sid: str, cwd: Path | None = None) -> _Connection:
        connection = _Connection(self.host)
        try:
            scratch = self.host.scratch(sid)
            env = _environment(scratch)
            env["CLAUDE_AGENT_ACP_PROTOCOL"] = "v1"
            env["CLAUDE_CODE_EXECUTABLE"] = str(self.config.claude)
            process = await self.host.launch(
                sid,
                self.config.node,
                (str(self.config.entry),),
                cwd=cwd if cwd is not None else scratch,
                env=env,
            )
        except AdapterError:
            raise
        except (OSError, RuntimeError, ValueError, KeyError):
            raise AcpError("launch-failed") from None
        connection.rpc = Rpc(process, connection.incoming, connection.failed)
        try:
            hello = await connection.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                        "auth": {"status": {}},
                    },
                },
            )
            if (
                type(hello.get("protocolVersion")) is not int
                or hello["protocolVersion"] != 1
                or _mapping(hello.get("agentInfo")).get("version") != _ADAPTER_VERSION
            ):
                raise AcpError("update-needed")
            connection.can_load = (
                _mapping(hello.get("agentCapabilities")).get("loadSession") is True
            )
            await connection.authorize()
            return connection
        except BaseException as error:
            await connection.close()
            if isinstance(error, RpcError):
                raise AcpError(_rpc_reason(error)) from None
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
        detail = _DETAILS.get(reason) if reason else None
        if missing:
            detail = f"Missing or unusable Claude ACP launch components ({', '.join(missing)})."
        return {
            "state": "blocked" if reason else "ready",
            "tool_version": version,
            "login": "Claude subscription" if reason is None else None,
            "missing": missing,
            "reason": reason,
            "detail": detail,
        }

    async def _setup(self, spec: SessionSpec, native_id: str | None = None) -> _Connection:
        if self._missing():
            raise AcpError("not-installed")
        if spec["profile"] != "neutral":
            raise AcpError("unsupported")
        if not spec["folder"].is_absolute() or not spec["folder"].is_dir():
            raise AcpError("folder-missing")
        if native_id is not None and _NATIVE_ID.fullmatch(native_id) is None:
            raise AcpError("native-missing")
        await self._version()
        sid = spec["id"]
        connection = await self._connect(sid, spec["folder"])
        try:
            params = _setup_params(spec, persist_session=self.config.persist_session)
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
                    raise AcpError("update-needed")
                method = "session/load"
                params["sessionId"] = native_id
            reply = await connection.request(method, params)
            identifier = reply.get("sessionId", native_id)
            if (
                not isinstance(identifier, str)
                or _NATIVE_ID.fullmatch(identifier) is None
                or (native_id is not None and native_id != identifier)
            ):
                raise AcpError("stream-invalid")
            _verify_config(reply, spec["model"])
            await connection.authorize()
            connection.native_id = identifier
            return connection
        except BaseException as error:
            await connection.close()
            if isinstance(error, RpcError):
                reason = _rpc_reason(error, load=native_id is not None)
                if spec["model"] is not None and error.code == -32602:
                    reason = "model-unavailable"
                raise AcpError(reason) from None
            if isinstance(error, (OSError, RuntimeError, ValueError, KeyError)):
                raise AcpError("launch-failed") from None
            raise

    async def open(self, spec: SessionSpec) -> Opened:
        sid = spec["id"]
        if sid in self._sessions:
            raise AcpError("busy")
        connection = await self._setup(spec)
        assert connection.native_id is not None
        self._sessions[sid] = connection
        return {"native_id": connection.native_id, "state": "ready"}

    async def deliver(self, session: Session, delivery: Delivery, sink: EventSink) -> None:
        spec = session["spec"]
        connection = self._sessions.get(spec["id"])
        if connection is None or connection.native_id != session["native_id"]:
            raise AcpError("native-missing")
        sid = spec["id"]
        if connection.turn is not None or sid in self._preparing:
            raise AcpError("busy")
        turn = _Turn(
            delivery["id"],
            AcpTurn(
                delivery,
                sink,
                self.host.now,
                service_enabled=connection.service_enabled,
            ),
        )
        if connection.rpc.dead or connection.closing:
            replacement = await self._resume_delivery(session, connection, turn)
            if replacement is None:
                return
            connection = replacement
        if connection.auth_failure:
            raise AcpError(connection.auth_failure)
        try:
            await connection.prompt(turn, delivery["prompt"])
        except StreamError:
            raise AcpError("stream-invalid") from None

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
