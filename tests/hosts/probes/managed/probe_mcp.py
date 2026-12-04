"""Minimal stdio MCP server for the managed-session probe.

Tools:
  ping    returns "pong <n>".
  permit  answers a Claude Code --permission-prompt-tool request.

Every tools/call is appended as one JSON line (tool, arguments, timestamp, label)
to the file named by PROBE_LOG. PROBE_PERMIT is "allow" or "deny" (default deny).
PROBE_PERMIT_TOOLS is a comma list of tool names that "allow" may cover
(default "Write,Edit"); any other tool is always denied, so a probe run can never
approve a shell command.

The permit result is one text block whose text is {"behavior": "allow"} or
{"behavior": "deny", "message": ...}, with no structuredContent, as Claude Code's
documentation requires (code.claude.com/docs/en/errors, "Permission prompt tool
returned an invalid result").
"""

import json
import os
import sys
import time

TOOLS = [
    {
        "name": "ping",
        "description": "Probe tool. Call it when asked to ping.",
        "inputSchema": {"type": "object", "properties": {"n": {"type": "integer"}}},
    },
    {
        "name": "permit",
        "description": "Answers permission prompts for the probe.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string"},
                "input": {"type": "object"},
                "tool_use_id": {"type": "string"},
            },
        },
    },
]


def permit_decision(arguments: dict, env: dict) -> dict:
    allowed = {t for t in env.get("PROBE_PERMIT_TOOLS", "Write,Edit").split(",") if t}
    if env.get("PROBE_PERMIT", "deny") == "allow" and arguments.get("tool_name") in allowed:
        return {"behavior": "allow"}
    return {"behavior": "deny", "message": "Denied by the MACP managed-session probe."}


def call_tool(name: str, arguments: dict, env: dict) -> dict:
    if name == "ping":
        return {"content": [{"type": "text", "text": f"pong {arguments.get('n', 0)}"}]}
    if name == "permit":
        return {"content": [{"type": "text", "text": json.dumps(permit_decision(arguments, env))}]}
    return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}


def log_call(name: str, arguments: dict, env: dict) -> None:
    path = env.get("PROBE_LOG")
    if not path:
        return
    entry = {
        "ts": time.time(),
        "label": env.get("PROBE_LABEL", ""),
        "tool": name,
        "arguments": arguments,
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def handle(message: dict, env: dict):
    """Return the response for one JSON-RPC message, or None for a notification."""
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion", "2025-06-18")
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "probe", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        name, arguments = params.get("name", ""), params.get("arguments") or {}
        log_call(name, arguments, env)
        result = call_tool(name, arguments, env)
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": ident,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def main() -> None:
    env = dict(os.environ)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            response = handle(json.loads(line), env)
        except ValueError:
            continue
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
