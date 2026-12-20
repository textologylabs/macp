"""The MACP v3 process protocol over standard input and output.

One JSON-RPC 2.0 message per line. Requests run as separate tasks, so a waiting
interrupt never blocks reading. Every outgoing message is written under one lock.
Errors never carry peer content or tokens.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

from macpd.sessions.adapter import AdapterError, AdapterEvent, SettlePermission, valid_level

from . import __version__
from ._acp_rpc import _MAX_LINE, StreamError, _decode
from .driver import AcpDriver
from .host import ConnectorHost, scratch_root
from .settings import SettingsError, parse_settings
from .wire import (
    Object,
    agent_ops_from_wire,
    check_to_wire,
    decision_from_wire,
    delivery_from_wire,
    event_to_wire,
    open_deliveries_from_wire,
    session_from_wire,
    spec_from_wire,
)

_LOG = logging.getLogger(__name__)
_PROTOCOL = {"major": 1, "minor": 0}
_CAPABILITIES = {"modes": {"major": 1, "minor": 0}, "keepalive": {"major": 1, "minor": 0}}
_PROGRAM = {"name": "macp-acp-connector", "version": __version__}

Write = Callable[[bytes], Awaitable[None]]
RequestId = int | str
PermissionKey = tuple[str, str, str]


class _ProtocolError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _invalid(message: str = "Invalid params") -> _ProtocolError:
    return _ProtocolError(-32602, message)


@contextmanager
def _params() -> Iterator[None]:
    try:
        yield
    except (ValueError, KeyError, TypeError):
        raise _invalid() from None


def _encode(message: Object) -> bytes:
    return json.dumps(message, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _error(
    request_id: RequestId | None, code: int, message: str, data: Object | None = None
) -> Object:
    error: Object = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _pong(request_id: RequestId, params: Object) -> Object:
    ping_id, sent_at = params.get("pingId"), params.get("sentAt")
    if not isinstance(ping_id, str) or not isinstance(sent_at, str):
        return _error(request_id, -32602, "Invalid params")
    answered_at = (
        datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )
    result = {"pingId": ping_id, "sentAt": sent_at, "answeredAt": answered_at}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


class _Sink:
    """Buffer one request's events until its response is written."""

    def __init__(self, server: Server, session_id: str) -> None:
        self._server = server
        self._session_id = session_id
        self.buffer: list[AdapterEvent] | None = []

    async def __call__(self, event: AdapterEvent, /) -> None:
        self._server._hold(self._session_id, event)
        if self.buffer is not None:
            self.buffer.append(event)
            return
        async with self._server._lock:
            await self._server._emit(self._session_id, event)

    async def release(self) -> None:
        # Called under the write lock straight after the response.
        assert self.buffer is not None
        while self.buffer:
            await self._server._emit(self._session_id, self.buffer.pop(0))
        self.buffer = None


class Server:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._write: Write | None = None
        self._token: str | None = None
        self._host: ConnectorHost | None = None
        self._driver: AcpDriver | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._permissions: dict[PermissionKey, SettlePermission] = {}

    async def serve(self, reader: asyncio.StreamReader, write: Write) -> int:
        self._write = write
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    await self._send(_error(None, -32700, "Parse error"))
                    return 1
                if not line:
                    return 0
                if len(line.rstrip(b"\n")) > _MAX_LINE:
                    await self._send(_error(None, -32700, "Parse error"))
                    return 1
                try:
                    message = _decode(line)
                except StreamError:
                    await self._send(_error(None, -32700, "Parse error"))
                    continue
                if await self._receive(message):
                    return 0
        finally:
            await self._stop()

    async def _send(self, message: Object) -> None:
        async with self._lock:
            await self._raw(message)

    async def _raw(self, message: Object) -> None:
        assert self._write is not None
        await self._write(_encode(message))

    async def _receive(self, message: Object) -> bool:
        """Handle one decoded message. Return True once shutdown has been answered."""
        method = message.get("method")
        if "id" not in message or method is None:
            # Notifications and responses from the core carry nothing for this connector.
            return False
        request_id = message["id"]
        params = message.get("params", {})
        if (
            type(request_id) not in (int, str)
            or not isinstance(method, str)
            or not isinstance(params, dict)
        ):
            usable = request_id if type(request_id) in (int, str) else None
            await self._send(_error(usable, -32600, "Invalid Request"))
            return False
        if method == "initialize":
            await self._request(request_id, method, params)
            return False
        if self._driver is None:
            await self._send(_error(request_id, -32600, "Not initialized"))
            return False
        if method == "ping":
            # The keepalive is answered here and never reaches the agent.
            await self._send(_pong(request_id, params))
            return False
        if method == "shutdown":
            await self._stop()
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": {}})
            return True
        task = asyncio.create_task(self._request(request_id, method, params))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return False

    async def _request(self, request_id: RequestId, method: str, params: Object) -> None:
        sink: _Sink | None = None
        try:
            if method == "initialize":
                result = self._initialize(params)
            else:
                handler = self._handlers().get(method)
                if handler is None:
                    raise _ProtocolError(-32601, "Method not found")
                if method in ("session/deliver", "session/recover"):
                    with _params():
                        session_id = session_from_wire(params["session"])["spec"]["id"]
                    sink = _Sink(self, session_id)
                result = await handler(params, sink)
            response: Object = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except _ProtocolError as error:
            response = _error(request_id, error.code, error.message)
        except AdapterError as error:
            data: Object = {"reason": error.code}
            if error.detail:
                data["detail"] = error.detail
            response = _error(request_id, -32000, "Session failure", data)
        except Exception:
            _LOG.warning("The connector could not complete %s", method)
            response = _error(request_id, -32603, "Internal error")
        async with self._lock:
            await self._raw(response)
            if sink is not None:
                await sink.release()

    def _handlers(
        self,
    ) -> dict[str, Callable[[Object, _Sink | None], Awaitable[Object]]]:
        return {
            "session/check": self._check,
            "session/open": self._open,
            "session/deliver": self._deliver,
            "session/interrupt": self._interrupt,
            "session/recover": self._recover,
            "session/close": self._close,
            "session/settle_permission": self._settle,
            "session/set_permissions": self._set_permissions,
            "capability/modes/list": self._modes_list,
            "capability/modes/set": self._modes_set,
            "capability/keepalive/check": self._keepalive_check,
        }

    def _initialize(self, params: Object) -> Object:
        if self._driver is not None:
            raise _ProtocolError(-32600, "Already initialized")
        with _params():
            protocol = params["protocol"]
            if not isinstance(protocol, dict):
                raise TypeError
            major = protocol["major"]
            token = params["token"]
            if not isinstance(token, str):
                raise TypeError
            connector = params.get("connector")
            if connector is not None and not isinstance(connector, dict):
                raise TypeError
        if major != 1 or type(major) is not int:
            raise _invalid("Unsupported protocol version")
        try:
            settings = parse_settings(
                None if connector is None else connector.get("settings"), params.get("programs")
            )
        except SettingsError as error:
            raise _invalid(str(error)) from None
        # The token stays in memory. This connector makes no calls that need it yet.
        self._token = token
        self._host = ConnectorHost(scratch_root())
        self._driver = AcpDriver(self._host, settings)
        return {
            "protocol": dict(_PROTOCOL),
            "interfaces": ["session"],
            "capabilities": {name: dict(version) for name, version in _CAPABILITIES.items()},
            "program": dict(_PROGRAM),
        }

    @property
    def driver(self) -> AcpDriver:
        assert self._driver is not None
        return self._driver

    @property
    def host(self) -> ConnectorHost:
        assert self._host is not None
        return self._host

    async def _check(self, params: Object, sink: _Sink | None) -> Object:
        return check_to_wire(await self.driver.check())

    async def _open(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            spec = spec_from_wire(params["spec"])
            server = agent_ops_from_wire(params["agentOps"])
        self.host.remember_agent_ops(spec["id"], server)
        opened = await self.driver.open(spec)
        return {"nativeId": opened["native_id"], "state": opened["state"]}

    async def _deliver(self, params: Object, sink: _Sink | None) -> Object:
        assert sink is not None
        with _params():
            session = session_from_wire(params["session"])
            delivery = delivery_from_wire(params["delivery"])
        await self.driver.deliver(session, delivery, sink)
        return {}

    async def _interrupt(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            session = session_from_wire(params["session"])
            delivery_id = params["deliveryId"]
            if not isinstance(delivery_id, str):
                raise TypeError
        return {"forwarded": await self.driver.interrupt(session, delivery_id)}

    async def _recover(self, params: Object, sink: _Sink | None) -> Object:
        assert sink is not None
        with _params():
            session = session_from_wire(params["session"])
            open_deliveries = open_deliveries_from_wire(params["openDeliveries"])
            server = agent_ops_from_wire(params["agentOps"])
        self.host.remember_agent_ops(session["spec"]["id"], server)
        recovered = await self.driver.recover(session, open_deliveries, sink)
        return {"nativeId": recovered["native_id"], "state": recovered["state"]}

    async def _close(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            session = session_from_wire(params["session"])
            forget = params.get("forget", False)
            if not isinstance(forget, bool):
                raise TypeError
        session_id = session["spec"]["id"]
        try:
            await self.driver.close(session, forget=forget)
        finally:
            for key in [key for key in self._permissions if key[0] == session_id]:
                del self._permissions[key]
            self.host.forget_agent_ops(session_id)
        return {}

    async def _set_permissions(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            session = session_from_wire(params["session"])
            level = params["permissions"]
            if not isinstance(level, str) or not valid_level(level):
                raise TypeError
        await self.driver.set_permissions(session, level)
        return {}

    async def _settle(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            key = (params["sessionId"], params["deliveryId"], params["permissionId"])
            if not all(isinstance(part, str) for part in key):
                raise TypeError
            decision = decision_from_wire(params["decision"])
        settle = self._permissions.pop(key, None)
        if settle is None:
            raise _invalid("Unknown permission request")
        await settle(decision)
        return {}

    async def _keepalive_check(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            session_id = params["sessionId"]
            if not isinstance(session_id, str):
                raise TypeError
        return {"state": self.driver.liveness(session_id)}

    async def _modes_list(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            session_id = params["sessionId"]
            if not isinstance(session_id, str):
                raise TypeError
        modes, current = await self.driver.modes(session_id)
        listed: list[Object] = []
        for mode in modes:
            item: Object = {"id": mode.id, "name": mode.name}
            if mode.description is not None:
                item["description"] = mode.description
            listed.append(item)
        return {"modes": listed, "current": current}

    async def _modes_set(self, params: Object, sink: _Sink | None) -> Object:
        with _params():
            session_id, mode_id = params["sessionId"], params["modeId"]
            if not isinstance(session_id, str) or not isinstance(mode_id, str):
                raise TypeError
        return {"current": await self.driver.set_mode(session_id, mode_id)}

    def _hold(self, session_id: str, event: AdapterEvent) -> None:
        if event["kind"] == "permission":
            self._permissions[(session_id, event["delivery_id"], event["id"])] = event["settle"]

    async def _emit(self, session_id: str, event: AdapterEvent) -> None:
        """Write one event. The caller holds the write lock."""
        if event["kind"] == "ended":
            delivery_id = event["delivery_id"]
            for key in [key for key in self._permissions if key[:2] == (session_id, delivery_id)]:
                del self._permissions[key]
        await self._raw(
            {
                "jsonrpc": "2.0",
                "method": "session/event",
                "params": {"sessionId": session_id, "event": event_to_wire(event)},
            }
        )

    async def _stop(self) -> None:
        driver, host = self._driver, self._host
        self._driver = None
        if driver is not None:
            try:
                await driver.close_all()
            except Exception:
                _LOG.warning("The connector could not close every ACP session")
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._permissions.clear()
        if host is not None:
            self._host = None
            try:
                await host.close()
            except Exception:
                _LOG.warning("The connector could not reap every ACP child")
