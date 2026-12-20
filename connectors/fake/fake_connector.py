"""Test-only connector program: JSON-RPC 2.0 over stdio, one message per line.

It speaks the MACP v3 provider and connector process protocol (see the
contracts/v3 README) with deterministic, test-controlled behaviour. It uses the
standard library only and never imports the service. Its stdout carries only
protocol messages. The token from initialize is kept in memory and never
echoed, logged or written to disk.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_SESSION_FAILURE = -32000
_INVALID_PARAMS = -32602
_METHOD_NOT_FOUND = -32601
_REDACTED_TOKEN = "redacted-token-0000"
_READY_CHECK = {
    "state": "ready",
    "toolVersion": "1.0.0",
    "login": None,
    "missing": [],
    "reason": None,
    "detail": None,
}


def _version(text: str) -> dict[str, int]:
    major, minor = text.split(".")
    return {"major": int(major), "minor": int(minor)}


def _capabilities(text: str) -> dict[str, dict[str, int]]:
    capabilities = {}
    for item in filter(None, text.split(",")):
        name, version = item.split("=")
        capabilities[name] = _version(version)
    return capabilities


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fake_connector")
    parser.add_argument("--interfaces", default="session")
    parser.add_argument("--capabilities", default="")
    parser.add_argument("--protocol", default="1.0")
    parser.add_argument("--connector-id", default="fake")
    parser.add_argument("--connector-settings", default=None)
    parser.add_argument("--hang-initialize", action="store_true")
    parser.add_argument("--exit-initialize", action="store_true")
    parser.add_argument("--trace", action="store_true")
    return parser.parse_args(argv)


class _NoReply(Exception):
    """The method deliberately sends no response."""


class _Failure(Exception):
    def __init__(self, code: int, message: str, data: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class FakeConnector:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.interfaces = [item for item in options.interfaces.split(",") if item]
        self.capabilities = _capabilities(options.capabilities)
        self.protocol = _version(options.protocol)
        self.settings = (
            None if options.connector_settings is None else json.loads(options.connector_settings)
        )
        self.trace = Path.cwd() / "trace.jsonl" if options.trace else None
        self.control: Path | None = None
        self._token: str | None = None
        self.config: dict[str, object] = {"hang": []}
        self.opened: list[str] = []
        self.deliveries: list[str] = []
        self.interrupts: list[str] = []
        self.closed: list[dict[str, object]] = []
        self.recoveries: list[str] = []
        self.levels: list[dict[str, object]] = []
        self.wakes: list[dict[str, object]] = []
        self.pings: list[dict[str, object]] = []
        self.keepalive_checks: list[dict[str, object]] = []
        self.turns: dict[str, dict[str, object]] = {}

    # Wire

    def _record(self, message: dict[str, object]) -> None:
        if self.trace is None:
            return
        if message.get("method") == "initialize":
            params = dict(message["params"])
            params["token"] = _REDACTED_TOKEN
            message = {**message, "params": params}
        with self.trace.open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(message, separators=(",", ":")) + "\n")

    def send(self, message: dict[str, object]) -> None:
        message = {"jsonrpc": "2.0", **message}
        self._record(message)
        sys.stdout.buffer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        sys.stdout.buffer.flush()

    def raw(self, line: bytes) -> None:
        sys.stdout.buffer.write(line + b"\n")
        sys.stdout.buffer.flush()

    def run(self) -> None:
        for line in sys.stdin.buffer:
            message = json.loads(line)
            self._record(message)
            self.dispatch(message)

    def dispatch(self, message: dict[str, object]) -> None:
        method = message.get("method")
        if "id" not in message or not isinstance(method, str):
            return
        request_id = message["id"]
        params = message.get("params") or {}
        if method in self.config["hang"]:
            return
        try:
            result = self.handle(method, params)
        except _NoReply:
            return
        except _Failure as failure:
            error: dict[str, object] = {"code": failure.code, "message": failure.message}
            if failure.data is not None:
                error["data"] = failure.data
            self.send({"id": request_id, "error": error})
            return
        self.send({"id": request_id, "result": result})
        if method == "shutdown":
            sys.exit(0)

    def handle(self, method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "initialize":
            return self.initialize(params)
        if method == "shutdown":
            return {}
        if method == "ping":
            return self.ping(params)
        if method.startswith("fake/"):
            handler = getattr(self, "fake_" + method[len("fake/") :], None)
        elif method == "provider/connector" and "provider" in self.interfaces:
            return self.connector()
        elif method.startswith("session/") and "session" in self.interfaces:
            handler = getattr(self, "session_" + method[len("session/") :], None)
        elif method.startswith("capability/") and method.count("/") == 2:
            _, name, verb = method.split("/")
            offered = name in self.capabilities
            handler = getattr(self, f"capability_{name}_{verb}", None) if offered else None
        else:
            handler = None
        if handler is None:
            raise _Failure(_METHOD_NOT_FOUND, "Method not found")
        return handler(params)

    # Lifecycle

    def initialize(self, params: dict[str, object]) -> dict[str, object]:
        if self.options.exit_initialize:
            sys.stdout.flush()
            os._exit(3)
        if self.options.hang_initialize:
            raise _NoReply
        self._token = params.get("token")
        connector = params.get("connector") or {}
        control = (connector.get("settings") or {}).get("control")
        if isinstance(control, str):
            self.control = Path(control)
        return {
            "protocol": self.protocol,
            "interfaces": self.interfaces,
            "capabilities": self.capabilities,
            "program": {"name": "macp-fake-connector", "version": "1.0.0"},
        }

    def connector(self) -> dict[str, object]:
        connector: dict[str, object] = {"id": self.options.connector_id}
        if self.settings is not None:
            connector["settings"] = self.settings
        return {"connector": connector}

    def _failure(self, key: str) -> None:
        reason = self.config.get(key)
        if reason is not None:
            raise _Failure(_SESSION_FAILURE, "Session failure", {"reason": reason})

    # Sessions interface

    def session_check(self, params: dict[str, object]) -> dict[str, object]:
        if self.control is not None and (self.control / "check.json").exists():
            return json.loads((self.control / "check.json").read_text())
        return dict(_READY_CHECK)

    def session_open(self, params: dict[str, object]) -> dict[str, object]:
        spec = params["spec"]
        self.opened.append(spec["id"])
        return {"nativeId": f"fake-{spec['id']}", "state": "ready"}

    def session_deliver(self, params: dict[str, object]) -> dict[str, object]:
        self._failure("deliverError")
        session, delivery = params["session"], params["delivery"]
        self.deliveries.append(delivery["id"])
        self.turns[delivery["id"]] = {
            "sessionId": session["spec"]["id"],
            "nativeId": session["nativeId"],
            "prompt": delivery["prompt"],
            "seq": 0,
            "cancelled": False,
            "ended": False,
            "settlements": {},
        }
        return {}

    def session_interrupt(self, params: dict[str, object]) -> dict[str, object]:
        delivery_id = params["deliveryId"]
        self.interrupts.append(delivery_id)
        turn = self.turns.get(delivery_id)
        if turn is not None:
            turn["cancelled"] = True
        return {"forwarded": not self.config.get("ignoreStop", False)}

    def session_recover(self, params: dict[str, object]) -> dict[str, object]:
        self._failure("recoverError")
        session = params["session"]
        session_id = session["spec"]["id"]
        native_id = session["nativeId"]
        for item in params.get("openDeliveries", []):
            delivery = item["delivery"]
            self.turns[delivery["id"]] = {
                "sessionId": session_id,
                "nativeId": native_id,
                "prompt": delivery["prompt"],
                "seq": item["lastSequence"],
                "cancelled": False,
                "ended": False,
                "settlements": {},
            }
        self.recoveries.append(session_id)
        if self.control is not None:
            (self.control / f"recovered-{session_id}").write_text(native_id)
        answer = self.config.get("recoverAnswer")
        if isinstance(answer, dict):
            return dict(answer)
        return {"nativeId": native_id, "state": "ready"}

    def session_close(self, params: dict[str, object]) -> dict[str, object]:
        self.closed.append(
            {"sessionId": params["session"]["spec"]["id"], "forget": params.get("forget", False)}
        )
        return {}

    def session_set_permissions(self, params: dict[str, object]) -> dict[str, object]:
        self._failure("permissionsError")
        self.levels.append(
            {"sessionId": params["session"]["spec"]["id"], "permissions": params["permissions"]}
        )
        return {}

    def session_settle_permission(self, params: dict[str, object]) -> dict[str, object]:
        turn = self.turns.get(params["deliveryId"])
        if turn is not None:
            turn["settlements"][params["permissionId"]] = params["decision"]
        return {}

    def ping(self, params: dict[str, object]) -> dict[str, object]:
        previous = self.pings[-1]["pingId"] if self.pings else "ping-0-stale"
        self.pings.append(params)
        answer = {
            "pingId": params.get("pingId"),
            "sentAt": params.get("sentAt"),
            "answeredAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        mode = self.config.get("pingAnswer", "echo")
        if mode == "stale":
            answer["pingId"] = previous
        elif mode == "mismatch":
            answer["sentAt"] = "1970-01-01T00:00:00.000Z"
        return answer

    # Capabilities

    def capability_wake_deliver(self, params: dict[str, object]) -> dict[str, object]:
        self._failure("wakeError")
        self.wakes.append(params)
        return {"outcome": self.config.get("wakeOutcome", "woken")}

    def capability_keepalive_check(self, params: dict[str, object]) -> dict[str, object]:
        self.keepalive_checks.append(params)
        self._failure("keepaliveError")
        return {"state": self.config.get("liveness", "alive")}

    # Test controls

    def fake_emit(self, params: dict[str, object]) -> dict[str, object]:
        delivery_id = params.get("deliveryId")
        turn = self.turns.get(delivery_id)
        if turn is None:
            raise _Failure(_INVALID_PARAMS, "Unknown delivery")
        turn["seq"] += 1
        fields = {key: value for key, value in params.items() if key not in ("deliveryId", "at")}
        at = params.get("at") or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        event = {"deliveryId": delivery_id, "seq": turn["seq"], "at": at, **fields}
        if params.get("kind") == "ended":
            turn["ended"] = True
        self.send(
            {"method": "session/event", "params": {"sessionId": turn["sessionId"], "event": event}}
        )
        return {}

    def fake_configure(self, params: dict[str, object]) -> dict[str, object]:
        keys = (
            "deliverError",
            "recoverError",
            "recoverAnswer",
            "permissionsError",
            "ignoreStop",
            "hang",
            "wakeOutcome",
            "wakeError",
            "pingAnswer",
            "liveness",
            "keepaliveError",
        )
        for key in keys:
            if key in params:
                self.config[key] = params[key]
        return {}

    def fake_misbehave(self, params: dict[str, object]) -> dict[str, object]:
        action = params.get("action")
        if action == "crash":
            os._exit(3)
        if action == "garbage":
            self.raw(b"not json")
            raise _NoReply
        if action == "oversize":
            self.raw(b"x" * int(params["size"]))
            raise _NoReply
        if action == "stderr":
            sys.stderr.write("e" * 64 * 1024)
            sys.stderr.flush()
            return {}
        raise _Failure(_INVALID_PARAMS, "Unknown action")

    def fake_state(self, params: dict[str, object]) -> dict[str, object]:
        return {
            "opened": self.opened,
            "deliveries": self.deliveries,
            "interrupts": self.interrupts,
            "closed": self.closed,
            "recoveries": self.recoveries,
            "levels": self.levels,
            "wakes": self.wakes,
            "pings": self.pings,
            "keepaliveChecks": self.keepalive_checks,
            "turns": self.turns,
            "argv": sys.argv,
            "environ": dict(os.environ),
            "cwd": os.getcwd(),
            "pid": os.getpid(),
        }


if __name__ == "__main__":
    FakeConnector(_arguments(sys.argv[1:])).run()
