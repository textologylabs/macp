"""Bounded, ordered ACP v1 JSON-RPC over a host-owned stdio process."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from typing import Any

from macpd.sessions.adapter import ManagedProcess

_MAX_LINE = 4 * 1024 * 1024
_READ_SIZE = 64 * 1024
_WRITE_TIMEOUT = 5
_REAP_TIMEOUT = 11

Object = dict[str, Any]
RpcId = int | str
Response = Callable[[Object | None, "RpcError | None"], Awaitable[None]]


class StreamError(Exception):
    """Untrusted wire data or a broken connection. Never include peer content."""


class RpcError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__("The ACP peer refused the request.")
        self.code = code


def _object(pairs: list[tuple[str, Any]]) -> Object:
    obj: Object = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError
        obj[key] = value
    return obj


def _reject_constant(_: str) -> None:
    raise ValueError


def _finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError
    return value


def _validate_unicode(value: object) -> None:
    # json.loads accepts escaped lone surrogates even though they cannot be
    # represented in UTF-8 or stored by the service's SQLite writer.
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            item.encode("utf-8")
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _decode(line: bytes) -> Object:
    try:
        value = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
        if b"\\u" in line:
            _validate_unicode(value)
    except (ValueError, RecursionError):
        raise StreamError("Invalid ACP JSON.") from None
    if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
        raise StreamError("Invalid ACP message.")
    return value


class Rpc:
    def __init__(
        self,
        process: ManagedProcess,
        incoming: Callable[[str, Object, RpcId | None], Awaitable[None]],
        failed: Callable[[], Awaitable[None]],
    ) -> None:
        self.process = process
        self.incoming = incoming
        self.failed = failed
        self._ids = 0
        self._responses: dict[int, Response] = {}
        self._waiters: set[asyncio.Future[Object]] = set()
        self._write_lock = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None
        self.dead = False
        # The agent closed its output: it exited, not a read failure.
        self.eof = False
        self.reaped = asyncio.Event()
        self.reap_failed = False
        self._reader = asyncio.create_task(self._read())
        self._stderr = asyncio.create_task(self._drain_stderr())

    async def _write(self, body: Object, guard: Callable[[], bool] | None = None) -> None:
        try:
            wire = (
                json.dumps(
                    {"jsonrpc": "2.0", **body},
                    ensure_ascii=True,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("ascii")
                + b"\n"
            )
        except (ValueError, TypeError, RecursionError):
            raise StreamError("Invalid outgoing ACP message.") from None
        if len(wire) - 1 > _MAX_LINE:
            raise StreamError("Outgoing ACP message exceeds its size limit.")
        async with self._write_lock:
            if guard is not None and not guard():
                return
            if self.dead:
                raise StreamError("ACP connection is closed.")
            try:
                await asyncio.wait_for(self.process.write(wire), _WRITE_TIMEOUT)
            except asyncio.CancelledError:
                # The write may have buffered bytes before its drain was cancelled.
                self.abort()
                raise
            except (OSError, RuntimeError, asyncio.TimeoutError):
                self.abort()
                raise StreamError("ACP write failed.") from None

    async def issue(self, method: str, params: Object, response: Response) -> None:
        self._ids += 1
        request_id = self._ids
        self._responses[request_id] = response
        try:
            await self._write({"method": method, "params": params, "id": request_id})
        except BaseException:
            self._responses.pop(request_id, None)
            raise

    async def request(self, method: str, params: Object, timeout: float) -> Object:
        future: asyncio.Future[Object] = asyncio.get_running_loop().create_future()
        self._waiters.add(future)

        async def response(result: Object | None, error: RpcError | None) -> None:
            if future.done():
                return
            if error is not None:
                future.set_exception(error)
            else:
                assert result is not None
                future.set_result(result)

        try:
            await self.issue(method, params, response)
            return await asyncio.wait_for(future, timeout)
        finally:
            self._waiters.discard(future)
            # The response may have arrived before a cancelled write returned.
            if future.done() and not future.cancelled():
                future.exception()

    async def notify(self, method: str, params: Object) -> None:
        await self._write({"method": method, "params": params})

    async def reply(
        self,
        request_id: RpcId,
        result: Object,
        *,
        guard: Callable[[], bool] | None = None,
    ) -> None:
        await self._write({"id": request_id, "result": result}, guard)

    async def refuse(self, request_id: RpcId) -> None:
        await self._write(
            {
                "id": request_id,
                "error": {"code": -32601, "message": "Unsupported ACP method"},
            }
        )

    async def _dispatch(self, value: Object) -> None:
        request_id = value.get("id")
        if "method" in value:
            method, params = value["method"], value.get("params", {})
            if (
                not isinstance(method, str)
                or not method
                or not isinstance(params, dict)
                or "error" in value
                or "result" in value
                or ("id" in value and type(request_id) not in (str, int))
            ):
                raise StreamError("Invalid ACP request or notification.")
            await self.incoming(method, params, request_id)
            return
        if (
            type(request_id) is not int
            or request_id not in self._responses
            or "params" in value
            or (("error" in value) == ("result" in value))
        ):
            raise StreamError("Invalid or uncorrelated ACP response.")
        response = self._responses.pop(request_id)
        if "error" in value:
            error = value["error"]
            if (
                not isinstance(error, dict)
                or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
            ):
                raise StreamError("Invalid ACP error.")
            await response(None, RpcError(error["code"]))
        else:
            result = value["result"]
            # ACP uses EmptyResponse (null or {}) for void requests.
            if result is not None and not isinstance(result, dict):
                raise StreamError("Invalid ACP result.")
            await response(result if result is not None else {}, None)

    async def _read(self) -> None:
        buffer = bytearray()
        try:
            while chunk := await self.process.read_stdout(_READ_SIZE):
                parts = chunk.split(b"\n")
                buffer.extend(parts[0])
                if len(buffer) > _MAX_LINE:
                    raise StreamError("ACP message exceeds its size limit.")
                if len(parts) > 1:
                    await self._dispatch(_decode(bytes(buffer)))
                    for line in parts[1:-1]:
                        await self._dispatch(_decode(line))
                    buffer = bytearray(parts[-1])
            self.eof = True
        except (Exception, asyncio.CancelledError):
            # Failure details may contain peer content, including credentials.
            pass
        finally:
            self.dead = True
            self._responses.clear()
            for waiter in self._waiters:
                if not waiter.done():
                    waiter.set_exception(StreamError("ACP connection was lost."))
            self._start_reap()
            await self.reaped.wait()
            await self.failed()

    async def _drain_stderr(self) -> None:
        try:
            while await self.process.read_stderr(_READ_SIZE):
                pass
        except (Exception, asyncio.CancelledError):
            pass

    def abort(self) -> None:
        if not self.dead:
            self.dead = True
            if self._reader is not asyncio.current_task():
                self._reader.cancel()

    async def _reap(self) -> None:
        try:
            await asyncio.wait_for(self.process.terminate_group(), _REAP_TIMEOUT)
        except BaseException:
            self.reap_failed = True
            raise
        finally:
            self.reaped.set()
            self._stderr.cancel()
            _, pending = await asyncio.wait({self._reader}, timeout=_WRITE_TIMEOUT)
            if pending:
                self._reader.cancel()
            await asyncio.gather(self._reader, self._stderr, return_exceptions=True)

    def _start_reap(self) -> asyncio.Task[None]:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._reap())
            self._close_task.add_done_callback(_observe)
        return self._close_task

    async def stop_process(self) -> None:
        """Reap from a response handler without joining that handler's own reader."""
        self.dead = True
        self._start_reap()
        await self.reaped.wait()

    async def close(self) -> None:
        await asyncio.shield(self._start_reap())


def _observe(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()
