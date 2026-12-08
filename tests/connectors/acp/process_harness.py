"""A process-protocol client for the ACP connector, standing in for the core's host.

Every message in either direction is validated against contracts/v3/schemas/process.
AcpConnectorAdapter puts the SessionAdapter verbs on top, so the shared scenarios and
manager tests run through the process boundary.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from macpd.sessions.adapter import AdapterError

_CONTRACTS = Path(__file__).resolve().parents[3] / "contracts" / "v3" / "schemas"
SCHEMAS = {
    path.relative_to(_CONTRACTS).with_suffix("").as_posix(): json.loads(path.read_text())
    for path in (_CONTRACTS / "process").glob("*.json")
}
_VALIDATORS = {
    name: Draft202012Validator(schema, format_checker=FormatChecker())
    for name, schema in SCHEMAS.items()
}
# A fixed fixture value with the contract's token shape. It is not a credential.
TOKEN = "process-fixture-token-0123456789"
assert len(TOKEN) == 32
_STDERR_LINES = 2000
_STDOUT_LIMIT = 8 * 1024 * 1024
_EVENT_KEYS = {
    "deliveryId": "delivery_id",
    "toolKind": "tool_kind",
    "toolCallId": "tool_call_id",
    "toolInput": "tool_input",
    "expiresAt": "expires_at",
    "stopReason": "stop_reason",
}
_FIGURES = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cacheReadTokens": "cache_read_tokens",
    "cacheWriteTokens": "cache_write_tokens",
    "contextTokens": "context_tokens",
    "costUsd": "cost_usd",
}


def schema_name(method, suffix):
    return f"process/{method.replace('/', '-').replace('_', '-')}-{suffix}"


def validate(name, message):
    errors = sorted(_VALIDATORS[name].iter_errors(message), key=lambda error: error.path)
    if errors:
        raise AssertionError(f"{name} violation: {errors[0].message}")


def timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class ProtocolError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(f"{code} {message}")
        self.code = code
        self.message = message
        self.data = data


class ConnectorProcess:
    """One connector process. Requests start it lazily."""

    def __init__(self, settings, scratch_root, *, initialize=True):
        self.settings = settings
        self.scratch_root = Path(scratch_root)
        self.initialize = initialize
        self.process = None
        self.result = None
        self.received = []
        self.stderr_lines = deque(maxlen=_STDERR_LINES)
        self.on_stderr = None
        self.listeners = []
        self.violations = []
        self._pending = {}
        self._serial = 0
        self._starting = None
        self._tasks = []

    @classmethod
    async def start(cls, settings, scratch_root, **options):
        process = cls(settings, scratch_root, **options)
        await process.ensure_started()
        return process

    @property
    def exited(self):
        return self.process is not None and self.process.returncode is not None

    def initialize_params(self):
        return {
            "protocol": {"major": 1, "minor": 0},
            "token": TOKEN,
            "provider": "test-agent",
            "processScope": "provider",
            "connector": {"id": "acp", "settings": self.settings},
        }

    async def ensure_started(self):
        if self._starting is None:
            self._starting = asyncio.ensure_future(self._start())
        await self._starting

    async def _start(self):
        environment = {
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(self.scratch_root),
            "HOME": os.environ["HOME"],
            **{name: value for name, value in os.environ.items() if name.startswith("COVERAGE_")},
        }
        self.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "macp_connector_acp",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
            limit=_STDOUT_LIMIT,
        )
        self._tasks = [
            asyncio.create_task(self._read()),
            asyncio.create_task(self._read_stderr()),
        ]
        if self.initialize:
            self.result = await self._call("initialize", self.initialize_params())

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                try:
                    self._incoming(json.loads(line))
                except Exception as error:
                    self.violations.append(f"Invalid connector output: {error}")
        finally:
            for future in self._pending.values():
                if not future[1].done():
                    future[1].set_exception(ProtocolError(None, "Connector exited"))
            self._pending.clear()
            for listener in self.listeners:
                listener(None)

    def _incoming(self, message):
        if "method" in message:
            if message.get("method") != "session/event" or "id" in message:
                raise AssertionError("The connector sent an unexpected request")
            validate("process/session-event", message)
            self.received.append(("event", message["params"]))
            for listener in self.listeners:
                listener(message["params"])
            return
        identifier = message.get("id")
        self.received.append(("response", identifier))
        method, future = self._pending.pop(identifier, (None, None))
        name = "process/error-response" if "error" in message else None
        if future is None:
            validate("process/error-response", message)
            if identifier is not None:
                self.violations.append(f"Unsolicited response: {json.dumps(message)[:200]}")
            # An error with a null id answers a line that could not be read.
            return
        try:
            validate(name or schema_name(method, "response"), message)
        except AssertionError as error:
            self.violations.append(str(error))
            if not future.done():
                future.set_exception(error)
            return
        if future.done():
            # The caller stopped waiting, for example a cancelled interrupt.
            return
        if "error" in message:
            error = message["error"]
            future.set_exception(ProtocolError(error["code"], error["message"], error.get("data")))
        else:
            future.set_result(message["result"])

    async def _read_stderr(self):
        while line := await self.process.stderr.readline():
            text = line.decode("utf-8", "replace").rstrip("\n")
            self.stderr_lines.append(text)
            if self.on_stderr is not None:
                self.on_stderr(text)

    def _next_id(self):
        self._serial += 1
        return self._serial

    async def send(self, message, *, method=None, timeout=30, check=True):
        """Send one message. With an id, wait for and return the response or raise."""
        if check:
            validate(schema_name(message["method"], "request"), message)
        identifier = message.get("id")
        future = None
        if identifier is not None:
            future = asyncio.get_running_loop().create_future()
            self._pending[identifier] = (method or message["method"], future)
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()
        if future is not None:
            return await asyncio.wait_for(future, timeout)
        return None

    async def _call(self, method, params, timeout=30):
        message = {"jsonrpc": "2.0", "id": self._next_id(), "method": method}
        if params is not None:
            message["params"] = params
        return await self.send(message, timeout=timeout)

    async def request(self, method, params=None, timeout=30):
        await self.ensure_started()
        return await self._call(method, params, timeout)

    async def wait(self, condition, description, timeout=10):
        async def poll():
            while not condition():
                await asyncio.sleep(0.005)

        try:
            await asyncio.wait_for(poll(), timeout)
        except asyncio.TimeoutError:
            raise AssertionError(f"Timed out waiting for {description}") from None

    async def shutdown(self):
        """Send shutdown, wait for exit 0 and fail on any protocol violation."""
        if self.process is None:
            return
        try:
            if self.process.returncode is None:
                try:
                    assert await self._call("shutdown", {}) == {}
                except ProtocolError as error:
                    # An uninitialized connector refuses shutdown and stops at end of input.
                    assert error.code == -32600
                    self.process.stdin.close()
                assert await asyncio.wait_for(self.process.wait(), 30) == 0
            await asyncio.gather(*self._tasks)
        finally:
            self.kill()
        if self.violations:
            raise AssertionError("; ".join(self.violations))

    def kill(self):
        """Stop a connector left running by a failed test, without its event loop."""
        if self.process is not None and self.process.returncode is None:
            try:
                os.kill(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


class ConnectorError(AdapterError):
    def __init__(self, code, detail):
        self.code = code
        self.detail = detail
        super().__init__(detail)


def _failure(error):
    if isinstance(error, ProtocolError) and error.code == -32000:
        return ConnectorError(error.data["reason"], error.data.get("detail", ""))
    return ConnectorError("stream-invalid", "The connector returned an invalid answer.")


def spec_to_wire(spec):
    return {**spec, "folder": str(spec["folder"])}


def session_to_wire(session):
    return {
        "spec": spec_to_wire(session["spec"]),
        "kind": session["kind"],
        "nativeId": session["native_id"],
        "state": session["state"],
        "toolVersion": session["tool_version"],
        "hasCompletedTurn": session["has_completed_turn"],
    }


def delivery_to_wire(delivery):
    return {
        "id": delivery["id"],
        "frame": json.loads(json.dumps(dict(delivery["frame"]))),
        "prompt": delivery["prompt"],
        "expiresAt": timestamp(delivery["expires_at"]),
    }


def agent_ops_to_wire(server):
    return {
        "name": server["name"],
        "command": str(server["command"]),
        "args": list(server["args"]),
        "env": dict(server["env"]),
    }


def event_from_wire(event, settle):
    result = {}
    for key, value in event.items():
        if key == "figures":
            value = {_FIGURES[name]: item for name, item in value.items()}
        elif key in ("at", "expiresAt"):
            value = parse_time(value)
        result[_EVENT_KEYS.get(key, key)] = value
    if result["kind"] == "permission":
        result["settle"] = settle(result["delivery_id"], result["id"])
    return result


class AcpConnectorAdapter:
    """SessionAdapter verbs over a connector process."""

    def __init__(self, host, process):
        self.host = host
        self.process = process
        self._sinks = {}
        self.sink_errors = []
        self._queue = asyncio.Queue()
        self._consumer = None
        process.listeners.append(self._incoming)

    def _incoming(self, params):
        if self._consumer is None:
            self._consumer = asyncio.get_running_loop().create_task(self._consume())
        self._queue.put_nowait(params)

    async def _consume(self):
        while (params := await self._queue.get()) is not None:
            session_id = params["sessionId"]
            event = event_from_wire(
                params["event"],
                lambda delivery_id, permission_id: self._settle(
                    session_id, delivery_id, permission_id
                ),
            )
            sink = self._sinks.get(event["delivery_id"])
            if sink is None:
                continue
            if event["kind"] == "ended":
                self._sinks.pop(event["delivery_id"], None)
            try:
                await sink(event)
            except Exception as error:
                # As in-process, a failing sink is the manager's concern, not a protocol
                # violation. A restart closes the old manager's store under its sink.
                self.sink_errors.append(error)

    def _settle(self, session_id, delivery_id, permission_id):
        async def settle(decision, /):
            try:
                await self.process.request(
                    "session/settle_permission",
                    {
                        "sessionId": session_id,
                        "deliveryId": delivery_id,
                        "permissionId": permission_id,
                        "decision": None if decision is None else dict(decision),
                    },
                )
            except ProtocolError as error:
                # A permission is settled once. Later settlements are no-ops, as in-process.
                if error.code != -32602:
                    raise _failure(error) from None

        return settle

    async def _request(self, method, params):
        try:
            return await self.process.request(method, params)
        except ProtocolError as error:
            raise _failure(error) from None

    async def check(self):
        result = await self._request("session/check", {})
        return {
            "state": result["state"],
            "tool_version": result["toolVersion"],
            "login": result["login"],
            "missing": result["missing"],
            "reason": result["reason"],
            "detail": result["detail"],
        }

    async def open(self, spec):
        server = agent_ops_to_wire(self.host.agent_ops_server(spec["id"]))
        result = await self._request(
            "session/open", {"spec": spec_to_wire(spec), "agentOps": server}
        )
        return {"native_id": result["nativeId"], "state": result["state"]}

    async def deliver(self, session, delivery, sink):
        self._sinks[delivery["id"]] = sink
        try:
            await self._request(
                "session/deliver",
                {"session": session_to_wire(session), "delivery": delivery_to_wire(delivery)},
            )
        except BaseException:
            self._sinks.pop(delivery["id"], None)
            raise

    async def interrupt(self, session, delivery_id):
        result = await self._request(
            "session/interrupt", {"session": session_to_wire(session), "deliveryId": delivery_id}
        )
        return result["forwarded"]

    async def recover(self, session, open_deliveries, sink):
        for item in open_deliveries:
            self._sinks[item["delivery"]["id"]] = sink
        server = agent_ops_to_wire(self.host.agent_ops_server(session["spec"]["id"]))
        result = await self._request(
            "session/recover",
            {
                "session": session_to_wire(session),
                "openDeliveries": [
                    {
                        "delivery": delivery_to_wire(item["delivery"]),
                        "lastSequence": item["last_sequence"],
                    }
                    for item in open_deliveries
                ],
                "agentOps": server,
            },
        )
        return {"native_id": result["nativeId"], "state": result["state"]}

    async def modes(self, session):
        result = await self._request("capability/modes/list", {"sessionId": session["spec"]["id"]})
        return result["modes"], result["current"]

    async def set_mode(self, session, mode_id):
        result = await self._request(
            "capability/modes/set", {"sessionId": session["spec"]["id"], "modeId": mode_id}
        )
        return result["current"]

    async def close(self, session, *, forget=False):
        if self.process.exited:
            # The connector already reaped its ACP children when it stopped.
            return
        params = {"session": session_to_wire(session)}
        if forget:
            params["forget"] = True
        await self._request("session/close", params)


class ConnectorDriver:
    """A SessionConfig driver factory with one connector process per adapter."""

    def __init__(self, settings, scratch_root):
        self.settings = settings
        self.scratch_root = Path(scratch_root)
        self.processes = []

    def __call__(self, host):
        self.scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        process = ConnectorProcess(self.settings, self.scratch_root)
        self.processes.append(process)
        return AcpConnectorAdapter(host, process)

    async def shutdown(self):
        for process in self.processes:
            await process.shutdown()

    def kill(self):
        for process in self.processes:
            process.kill()


def connector_driver(settings, scratch_root):
    return ConnectorDriver(settings, scratch_root)
