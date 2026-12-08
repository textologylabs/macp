"""Synthetic ACP peer that queues a real bundled MCP request without letting it read."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from acp_fake import ALLOW, DENY, Peer

_MCP_BOOTSTRAP = """
import os
import sys

# The test holds the read gate open for the life of this process group.
gate, report, *argv = sys.argv[1:]
os.write(int(report), b"ready")
os.close(int(report))
if os.read(int(gate), 1) != b"r":
    raise SystemExit(0)
os.close(int(gate))
os.execve(argv[0], argv, os.environ)
"""


class QueuedMcpPeer(Peer):
    def __init__(self) -> None:
        super().__init__()
        self.server = None
        self.queue_mcp = False
        self.child: subprocess.Popen[bytes] | None = None
        self.gate: int | None = None

    def dispatch(self, message: dict) -> None:
        method = message.get("method")
        if method in {"session/new", "session/load"}:
            self.queue_mcp = method == "session/new"
            self.server = message["params"]["mcpServers"][0]
        if method == "session/cancel" and self.prompt_id is not None and self.queue_mcp:
            self.update("tool_call_update", toolCallId="queued-guide", status="failed")
        super().dispatch(message)

    def send(self, **message: object) -> None:
        if self.queue_mcp and self.settings.get("ambiguous"):
            params = message.get("params")
            if isinstance(params, dict):
                tool = params.get("toolCall") or params.get("update")
                if isinstance(tool, dict) and tool.get("name") == "mcp__macp__start_guide":
                    tool["_meta"]["claudeCode"]["parentToolUseId"] = "synthetic-subagent"
        super().send(**message)

    def prompt(self, request_id: object, params: dict) -> None:
        if not self.queue_mcp:
            super().prompt(request_id, params)
            return
        self.prompt_id = request_id
        self.scenario = "queued-mcp"
        self.tool("mcp__macp__start_guide", "queued-guide", [ALLOW, DENY])

    def permission_reply(self, message: dict) -> None:
        if not self.queue_mcp:
            super().permission_reply(message)
            return
        option = message["result"]["outcome"]["optionId"]
        if option == DENY["optionId"]:
            self.record({"private_tool_rejected": True})
            super().permission_reply(message)
            return
        assert option == ALLOW["optionId"]
        self.requests.pop(message["id"], None)
        assert self.server is not None
        gate_read, self.gate = os.pipe()
        report, report_write = os.pipe()
        try:
            command, args = self.server["command"], self.server["args"]
            env = {entry["name"]: entry["value"] for entry in self.server["env"]}
            child = self.child = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    _MCP_BOOTSTRAP,
                    str(gate_read),
                    str(report_write),
                    command,
                    *args,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                pass_fds=(gate_read, report_write),
            )
        finally:
            for fd in (gate_read, report_write):
                os.close(fd)
        try:
            assert os.read(report, 5) == b"ready"
        finally:
            os.close(report)
        assert child.stdin is not None
        frames = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "start_guide",
                    "arguments": json.loads((self.folder / "queued-guide.json").read_bytes())[
                        "input"
                    ],
                },
            },
        ]
        child.stdin.write(
            b"".join(json.dumps({"jsonrpc": "2.0", **frame}).encode() + b"\n" for frame in frames)
        )
        child.stdin.flush()
        self.record({"queued_mcp": {"child_pid": child.pid}})


if __name__ == "__main__":
    QueuedMcpPeer().run()
