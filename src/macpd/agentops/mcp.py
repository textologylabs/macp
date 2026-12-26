"""Bundled MCP stdio server for managed agent operations."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
from typing import Any, BinaryIO

from .credentials import PATH, SOCKET_ENV, TOKEN_ENV

_MAX_BODY = 256 * 1024
_MAX_LINE = _MAX_BODY + 4096
_MAX_DETAIL = 512
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_STEP = {
    "type": "object",
    "required": ["stepId", "text"],
    "properties": {
        "stepId": {"type": "string", "description": "ASCII identifier, unique in the plan."},
        "text": {"type": "string", "description": "What the human reads or does in this step."},
        "quote": {
            "type": "string",
            "description": (
                "Optional in a walkthrough, required in a drill: a passage copied exactly "
                "from the source, appearing there once."
            ),
        },
        "fragment": {"type": "string", "description": "URL sources only, for example L20-27."},
        "source": {
            "type": "object",
            "description": 'This step\'s own {"file": "<path>"}, listed in sources.',
        },
        "children": {
            "type": "array",
            "items": {"type": "object"},
            "description": "Nested steps of the same shape, at most 3 levels in all.",
        },
    },
}
_TOOL = {
    "name": "start_guide",
    "description": (
        "For a requested drill or walkthrough, call start_guide once with the plan, then give "
        'a readable reply. plan is {kind: "start", mode: same as kind, planId, revision: 1, '
        "fallback: the whole guide as plain text, source, steps: [{stepId, text}]}. source is "
        '{"request": true} for the user\'s message, {"url": "<URL from the message>"}, or '
        '{"file": "<file in the session folder>"} with that file in sources as '
        "{path, excerpt}, the excerpt copied exactly from the file. A drill needs at least two "
        "steps, each with a quote. A folder cannot be a source: for a walkthrough of folders, "
        'use {"request": true}, no sources, and one plain-text step per folder. A refusal '
        "names the field that is wrong."
    ),
    "inputSchema": {
        "type": "object",
        "required": ["kind", "plan"],
        "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "enum": ["drill", "walkthrough"]},
            "plan": {
                "type": "object",
                "required": ["kind", "mode", "planId", "revision", "fallback", "source", "steps"],
                "properties": {
                    "kind": {"type": "string", "enum": ["start"]},
                    "mode": {"type": "string", "enum": ["drill", "walkthrough"]},
                    "planId": {"type": "string", "description": "Your stable ASCII identifier."},
                    "revision": {"type": "integer", "minimum": 1},
                    "fallback": {
                        "type": "string",
                        "description": "The complete guide as readable plain text.",
                    },
                    "source": {
                        "type": "object",
                        "description": (
                            '{"request": true}, {"url": "<URL from the message>"} or '
                            '{"file": "<path listed in sources>"}.'
                        ),
                    },
                    "steps": {"type": "array", "minItems": 1, "maxItems": 32, "items": _STEP},
                },
            },
            "sources": {
                "type": "array",
                "maxItems": 32,
                "description": "Files the plan quotes. Each must be a file, not a folder.",
                "items": {
                    "type": "object",
                    "required": ["path", "excerpt"],
                    "additionalProperties": False,
                    "properties": {
                        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                        "excerpt": {"type": "string", "minLength": 1, "maxLength": 32768},
                    },
                },
            },
        },
    },
}
_OPERATION_ERRORS = frozenset(
    {
        "already_answered",
        "invalid_payload",
        "invalid_plan",
        "invalid_request",
        "not_member",
        "request_closed",
        "source_outside_folder",
        "stale_registration",
        "unauthorized",
        "unknown_request",
        "unsupported",
        "wrong_operation",
    }
)


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=10)
        self._path = path

    def connect(self) -> None:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(self.timeout)
            client.connect(self._path)
        except OSError:
            client.close()
            raise
        self.sock = client


def _encode(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise ValueError


def _error(id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}}


def _tool_result(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


class _Server:
    def __init__(self, path: str, token: str):
        self._path = path
        self._token = token
        self._initialized = False
        self._ready = False

    def _start_guide(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connection = _UnixConnection(self._path)
        try:
            packet = _encode({"op": "start_guide", "input": arguments})
            if len(packet) > _MAX_BODY:
                return _tool_result("invalid_payload", error=True)
            connection.request(
                "POST",
                PATH,
                packet,
                {
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            data = response.read(_MAX_BODY + 1)
            if len(data) > _MAX_BODY:
                return _tool_result("service_unavailable", error=True)
            if response.status == 200:
                return _tool_result("Guide staged. Give a readable reply.")
            payload = json.loads(data)
            error = payload.get("error") if isinstance(payload, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            if isinstance(code, str) and code in _OPERATION_ERRORS:
                assert isinstance(error, dict)
                detail = error.get("detail")
                if (
                    isinstance(detail, str)
                    and 0 < len(detail) <= _MAX_DETAIL
                    and self._token not in detail
                ):
                    return _tool_result(f"{code}: {detail}", error=True)
                return _tool_result(code, error=True)
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            pass
        finally:
            connection.close()
        return _tool_result("service_unavailable", error=True)

    def _valid_id(self, id: str) -> bool:
        try:
            id.encode("utf-8")
        except UnicodeError:
            return False
        return len(id) <= 256 and self._token not in id

    def handle(self, message: Any) -> dict[str, Any] | None:
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str)
        ):
            return _error(None, -32600, "Invalid Request")
        method = message["method"]
        if "id" not in message:
            if method == "notifications/initialized" and self._initialized:
                self._ready = True
            return None

        id = message["id"]
        if type(id) not in (int, str) or (isinstance(id, str) and not self._valid_id(id)):
            return _error(None, -32600, "Invalid Request")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(id, -32602, "Invalid params")

        result: dict[str, Any]
        if method == "initialize":
            if self._initialized or not isinstance(params.get("protocolVersion"), str):
                return _error(id, -32602, "Invalid params")
            self._initialized = True
            version = params["protocolVersion"]
            result = {
                "protocolVersion": version if version in _VERSIONS else _VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "macp", "version": "1"},
            }
        elif method == "ping":
            result = {}
        elif not self._ready:
            return _error(id, -32000, "Server not initialized")
        elif method == "tools/list":
            result = {"tools": [_TOOL]}
        elif method == "tools/call":
            if params.get("name") != "start_guide":
                return _error(id, -32602, "Unknown tool")
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                return _error(id, -32602, "Invalid params")
            result = self._start_guide(arguments)
        else:
            return _error(id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": id, "result": result}


def _run(reader: BinaryIO, writer: BinaryIO, server: _Server) -> None:
    response: dict[str, Any] | None
    while line := reader.readline(_MAX_LINE + 1):
        if len(line) > _MAX_LINE:
            writer.write(_encode(_error(None, -32700, "Parse error")) + b"\n")
            writer.flush()
            return
        try:
            message = json.loads(
                line.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant
            )
        except (ValueError, RecursionError):
            response = _error(None, -32700, "Parse error")
        else:
            response = server.handle(message)
        if response is not None:
            writer.write(_encode(response) + b"\n")
            writer.flush()


def main() -> int:
    path = os.environ.get(SOCKET_ENV)
    token = os.environ.get(TOKEN_ENV)
    if not path or not token:
        return 1
    try:
        _run(sys.stdin.buffer, sys.stdout.buffer, _Server(path, token))
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
