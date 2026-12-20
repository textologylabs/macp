"""A bounded, ordered JSON-RPC 2.0 channel over a host-owned stdio process."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from macpd.sessions.adapter import ManagedProcess

_READ_SIZE = 64 * 1024
_WRITE_TIMEOUT = 5
_METHOD_NOT_FOUND = -32601
_REQUEST_KEYS = frozenset({"jsonrpc", "id", "method", "params"})
_RESPONSE_KEYS = frozenset({"jsonrpc", "id", "result", "error"})

Object = dict[str, Any]
FailureReason = Literal["timeout", "stream-invalid"]


class ChannelFailure(Exception):
    """The channel is unusable. Never carries program content, which may hold secrets."""

    def __init__(self, reason: FailureReason) -> None:
        super().__init__(f"The program channel failed ({reason}).")
        self.reason: FailureReason = reason


class RemoteError(Exception):
    """A JSON-RPC error answer. The program stays usable."""

    def __init__(self, code: int, message: str, data: Object | None) -> None:
        super().__init__("The program refused the request.")
        self.code = code
        self.message = message
        self.data = data


class RequestExpired(Exception):
    """A request given up on timeout without failing the channel. Its late answer is dropped."""


class OversizeMessage(Exception):
    """An outgoing message exceeds the size limit. Only that call fails."""


class ProtocolViolation(Exception):
    """Raised by a notification handler for a malformed notification. Fails the channel."""


class _StreamInvalid(Exception):
    pass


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
        raise _StreamInvalid from None
    if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
        raise _StreamInvalid
    return value


class Channel:
    """One program's stdio. Responses are correlated; notifications are handled in order."""

    def __init__(
        self,
        process: ManagedProcess,
        *,
        max_message: int,
        notification: Callable[[str, Object], Awaitable[None]],
        closed: Callable[[ChannelFailure], Awaitable[None]],
    ) -> None:
        self.process = process
        self.max_message = max_message
        self._notification = notification
        self._closed = closed
        self._ids = 0
        self._pending: dict[int, asyncio.Future[Object]] = {}
        # Requests whose caller was cancelled. Their late answers are dropped.
        self._abandoned: set[int] = set()
        self._write_lock = asyncio.Lock()
        self.failure: ChannelFailure | None = None
        self._closing = False
        self._closed_task: asyncio.Task[None] | None = None
        self._reader = asyncio.create_task(self._read())
        self._stderr = asyncio.create_task(self._drain_stderr())

    @property
    def usable(self) -> bool:
        return self.failure is None and not self._closing

    def fail(self, reason: FailureReason) -> None:
        """Fail a usable channel, as a timeout or invalid stream would, and report it once."""
        if self.usable:
            self._fail(reason)

    def _fail(self, reason: FailureReason) -> ChannelFailure:
        if self.failure is not None:
            return self.failure
        failure = self.failure = ChannelFailure(reason)
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ChannelFailure(reason))
        self._pending.clear()
        if self._reader is not asyncio.current_task():
            self._reader.cancel()
        if not self._closing:
            self._closed_task = asyncio.create_task(self._report(failure))
            self._closed_task.add_done_callback(_observe)
        return failure

    async def _report(self, failure: ChannelFailure) -> None:
        await self._closed(failure)

    def _encode(self, body: Object) -> bytes:
        try:
            wire = json.dumps(
                {"jsonrpc": "2.0", **body},
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("ascii")
        except (ValueError, TypeError, RecursionError):
            raise OversizeMessage("The outgoing message cannot be encoded.") from None
        if len(wire) > self.max_message:
            raise OversizeMessage("The outgoing message exceeds its size limit.")
        return wire + b"\n"

    async def _write(self, wire: bytes) -> None:
        async with self._write_lock:
            if not self.usable:
                raise self.failure or ChannelFailure("stream-invalid")
            try:
                await asyncio.wait_for(self.process.write(wire), _WRITE_TIMEOUT)
            except asyncio.CancelledError:
                # The write may have buffered part of a line before it was cancelled.
                self._fail("stream-invalid")
                raise
            except (OSError, RuntimeError, asyncio.TimeoutError):
                raise self._fail("stream-invalid") from None

    async def request(
        self,
        method: str,
        params: Object,
        timeout: float,
        *,
        abandon_on_timeout: bool = False,
    ) -> Object:
        """Send a request and wait for its answer.

        A timeout fails the channel, unless abandon_on_timeout is set: then it
        raises RequestExpired, the channel stays usable and a late answer is dropped.
        """
        if not self.usable:
            raise self.failure or ChannelFailure("stream-invalid")
        self._ids += 1
        request_id = self._ids
        wire = self._encode({"id": request_id, "method": method, "params": params})
        future: asyncio.Future[Object] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write(wire)
            try:
                return await asyncio.wait_for(asyncio.shield(future), timeout)
            except asyncio.TimeoutError:
                if future.done():
                    return future.result()
                if abandon_on_timeout:
                    raise RequestExpired("The program did not answer in time.") from None
                raise self._fail("timeout") from None
        finally:
            self._pending.pop(request_id, None)
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()
                self._abandoned.add(request_id)

    async def notify(self, method: str, params: Object) -> None:
        await self._write(self._encode({"method": method, "params": params}))

    async def _refuse(self, request_id: object) -> None:
        error = {"code": _METHOD_NOT_FOUND, "message": "Method not found"}
        await self._write(self._encode({"id": request_id, "error": error}))

    async def _dispatch(self, value: Object) -> None:
        if "method" in value:
            method, params = value["method"], value.get("params", {})
            request_id = value.get("id")
            if (
                not value.keys() <= _REQUEST_KEYS
                or not isinstance(method, str)
                or not method
                or not isinstance(params, dict)
                or ("id" in value and type(request_id) not in (str, int))
            ):
                raise _StreamInvalid
            if "id" in value:
                # The core implements no methods for programs to call.
                await self._refuse(request_id)
                return
            try:
                await self._notification(method, params)
            except ProtocolViolation:
                raise _StreamInvalid from None
            except Exception:
                # The handler owns its diagnostics; one bad handler call is not a stream fault.
                pass
            return
        request_id = value.get("id")
        if type(request_id) is int and request_id in self._abandoned:
            self._abandoned.discard(request_id)
            return
        if (
            not value.keys() <= _RESPONSE_KEYS
            or type(request_id) is not int
            or request_id not in self._pending
            or ("error" in value) == ("result" in value)
        ):
            raise _StreamInvalid
        future = self._pending.pop(request_id)
        if "error" in value:
            error = value["error"]
            if (
                not isinstance(error, dict)
                or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
                or not isinstance(error.get("data", {}), dict)
            ):
                raise _StreamInvalid
            if not future.done():
                future.set_exception(
                    RemoteError(error["code"], error["message"], error.get("data"))
                )
            return
        result = value["result"]
        if not isinstance(result, dict):
            raise _StreamInvalid
        if not future.done():
            future.set_result(result)

    async def _read(self) -> None:
        buffer = bytearray()
        try:
            while chunk := await self.process.read_stdout(_READ_SIZE):
                parts = chunk.split(b"\n")
                buffer.extend(parts[0])
                if len(buffer) > self.max_message:
                    raise _StreamInvalid
                if len(parts) > 1:
                    await self._dispatch(_decode(bytes(buffer)))
                    for line in parts[1:-1]:
                        if len(line) > self.max_message:
                            raise _StreamInvalid
                        await self._dispatch(_decode(line))
                    buffer = bytearray(parts[-1])
                    if len(buffer) > self.max_message:
                        raise _StreamInvalid
        except asyncio.CancelledError:
            return
        except Exception:
            # Failure details may contain program content, including credentials.
            pass
        self._fail("stream-invalid")

    async def _drain_stderr(self) -> None:
        try:
            while await self.process.read_stderr(_READ_SIZE):
                pass
        except (Exception, asyncio.CancelledError):
            pass

    async def close(self) -> None:
        """Close intentionally. Pending requests fail and `closed` is not called."""
        if self._closing:
            return
        self._closing = True
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ChannelFailure("stream-invalid"))
        self._pending.clear()
        tasks = [
            task for task in (self._reader, self._stderr) if task is not asyncio.current_task()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _observe(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()
