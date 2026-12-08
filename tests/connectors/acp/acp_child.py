"""Test-controlled ACP subprocess. Its stdout carries only ACP JSON-RPC."""

from __future__ import annotations

import json
import os
import selectors
import sys
from pathlib import Path
from uuid import uuid4

# Reuse the existing synthetic ACP handshake and JSON-RPC framing.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from acp_fake import ALLOW, DENY, Peer, _settings  # noqa: E402

LAUNCHES = "acp-child-launches.jsonl"


class ConformanceChild(Peer):
    def __init__(self):
        super().__init__()
        self.scratch = Path(os.environ["CLAUDE_CODE_TMPDIR"])
        # Peer merged the entry directory and cwd settings. The session scratch wins.
        self.settings = self.settings | _settings(self.scratch)
        self.native_id = str(uuid4())
        self.prompt_count = 0
        self.usage = None
        self.cancelled = False
        self.context = ""

    def dispatch(self, message):
        method = message.get("method")
        if method == "session/load":
            (self.scratch / "loaded").write_text(message["params"]["sessionId"])
            super().dispatch(message)
        elif method == "session/cancel":
            assert message["params"]["sessionId"] == self.native_id
            self.cancelled = True
            (self.scratch / "cancelled").touch()
        else:
            super().dispatch(message)

    def prompt(self, request_id, params):
        assert self.prompt_id is None
        assert params["sessionId"] == self.native_id
        self.prompt_id = request_id
        self.prompt_count += 1
        self.usage = None
        self.cancelled = False
        (self.scratch / "cancelled").unlink(missing_ok=True)
        self.prompt_text = params["prompt"][0]["text"]
        (self.scratch / f"prompt-{self.prompt_count}").touch()

    def permission_reply(self, message):
        tool = self.requests.pop(message["id"])
        outcome = message["result"]["outcome"]
        assert outcome["outcome"] == "selected"
        option = outcome["optionId"]
        # The scenario labels the expected owner decision in the incoming native prompt.
        expected = next(
            choice
            for choice in ("allow", "deny")
            if f"owner decision {choice}." in self.prompt_text
        )
        assert option == {"allow": ALLOW["optionId"], "deny": DENY["optionId"]}[expected]
        status = "completed" if option == ALLOW["optionId"] else "failed"
        self.update("tool_call_update", toolCallId=tool["toolCallId"], status=status)
        self.text("The action succeeded.")
        self.finish()

    def finish(self, stop="end_turn"):
        assert self.prompt_id is not None
        data = {"usage": self.usage} if self.usage is not None else {}
        self.result(self.prompt_id, stopReason=stop, **data)
        self.prompt_id = None

    def command(self, command, value):
        assert self.prompt_id is not None
        if command == "text":
            self.text(value)
        elif command == "usage":
            self.usage = {"inputTokens": 4, "outputTokens": 2, "totalTokens": 6}
        elif command == "finish":
            if value == "cancelled":
                assert self.cancelled
            self.finish(value)
        elif command == "remember":
            assert value in self.prompt_text
            self.context = value
            self.text("I will remember it.")
            self.finish()
        elif command == "recall":
            self.text(self.context or "I do not remember.")
            self.finish()
        elif command == "permission":
            self.tool("Bash", "fixture-tool", [ALLOW, DENY])
        else:
            raise AssertionError(command)

    def run(self):
        pending = b""
        control = self.scratch / "command.json"
        with selectors.DefaultSelector() as selector:
            selector.register(sys.stdin, selectors.EVENT_READ)
            while True:
                if selector.select(timeout=0.005):
                    chunk = os.read(sys.stdin.fileno(), 65536)
                    if not chunk:
                        return
                    *lines, pending = (pending + chunk).split(b"\n")
                    for line in lines:
                        self.dispatch(json.loads(line))
                if control.exists():
                    command, value = json.loads(control.read_text())
                    self.command(command, value)
                    control.unlink()


if __name__ == "__main__":
    # The connector launches this child, so the case root keeps its command line for
    # the conformance host's launches surface.
    with (Path(__file__).parent / LAUNCHES).open("a", encoding="utf-8") as launches:
        launches.write(json.dumps(sys.orig_argv) + "\n")
    ConformanceChild().run()
