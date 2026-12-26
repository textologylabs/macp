"""Deterministic JSON-lines ACP child for driver and conformance tests.

The selected prompts are fixture labels. The peer never executes their text
or any tool, opens a login store, starts MCP, or writes a native transcript.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

NATIVE_ID = "91cb4d39-ea26-4f5d-8259-ea01fdf5e7ac"
OTHER_NATIVE_ID = "3045a89b-751d-4201-acb9-166dd2a1a40e"
CONFIG = ".acp-fake.json"
WIRE = ".acp-fake-wire.jsonl"
DESCENDANT_LOCK = ".acp-fake-descendant"
# The session modes the fake agent lists; session/new and session/load honour any of them.
# A configured "modes" list replaces them for session/new and session/load.
MODES = ("default", "acceptEdits", "plan")
IGNORE_CANCEL = {"cancel-ignore", "no-deny-ignore", "auth-loss-ignore"}
TWO_PERMISSIONS = {"two-permissions", "withdraw-pending", "withdraw-decided"}
_DESCENDANT = """
import fcntl
import signal
import sys

with open(sys.argv[1], "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("locked", flush=True)
    signal.pause()
"""
ALLOW = {"kind": "allow_once", "name": "Allow once", "optionId": "one-yes"}
DENY = {"kind": "reject_once", "name": "Reject once", "optionId": "one-no"}
ALWAYS = {"kind": "allow_always", "name": "Always allow", "optionId": "always"}
USAGE = {
    "inputTokens": 2,
    "outputTokens": 7,
    "totalTokens": 50,
    "cachedReadTokens": 10,
    "cachedWriteTokens": 31,
}
# Keys the child interpreter adds to its own environment after exec: PEP 538
# locale coercion sets LC_CTYPE, and on macOS an interpreter that links
# CoreFoundation (python.org framework builds, Homebrew) sets
# __CF_USER_TEXT_ENCODING. Neither comes from the launcher.
STARTUP_ENV = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
LAUNCH_ENV = {
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "TMPDIR",
    "CLAUDE_CODE_TMPDIR",
    "CLAUDE_CODE_EXECUTABLE",
    "CLAUDE_AGENT_ACP_PROTOCOL",
    "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR",
} | STARTUP_ENV


def configure(folder: Path, **settings: object) -> None:
    (folder / CONFIG).write_text(json.dumps(settings), encoding="utf-8")


def wire(folder: Path) -> list[dict]:
    path = folder / WIRE
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _settings(folder: Path) -> dict:
    path = folder / CONFIG
    return json.loads(path.read_text()) if path.exists() else {}


def _redacted(value: object) -> object:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key == "env" and isinstance(item, dict):
                result[key] = sorted(item)
            elif key == "env" and isinstance(item, list):
                result[key] = [
                    {"name": entry["name"], "value": "[fixture-redacted]"} for entry in item
                ]
            elif isinstance(item, str) and any(
                word in key.casefold()
                for word in ("token", "secret", "credential", "authorization")
            ):
                result[key] = "[fixture-redacted]"
            else:
                result[key] = _redacted(item)
        return result
    if isinstance(value, list):
        return [_redacted(item) for item in value]
    return value


class Peer:
    def __init__(self) -> None:
        self.folder = Path.cwd()
        self.settings = _settings(Path(__file__).absolute().parent) | _settings(self.folder)
        self.native_id = self.settings.get("new_id", NATIVE_ID)
        self.prompt_id = None
        self.scenario = ""
        self.requests: dict[str, dict] = {}
        self.serial = 0
        self.descendant = None

    def record(self, item: dict) -> None:
        with (self.folder / WIRE).open("a", encoding="utf-8") as target:
            target.write(json.dumps({"pid": os.getpid(), **_redacted(item)}) + "\n")

    def send(self, **message: object) -> None:
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

    def result(self, identifier: object, **data: object) -> None:
        self.send(id=identifier, result=data)

    def error(self, identifier: object, code: int, message: str) -> None:
        self.send(id=identifier, error={"code": code, "message": message})

    def update(self, update: str, *, session_id: str | None = None, **data: object) -> None:
        self.send(
            method="session/update",
            params={
                "sessionId": session_id or self.native_id,
                "update": {"sessionUpdate": update, **data},
            },
        )

    def text(self, text: str, *, session_id: str | None = None) -> None:
        self.update(
            "agent_message_chunk", session_id=session_id, content={"type": "text", "text": text}
        )

    def finish(self, stop: str = "end_turn", *, usage: bool = False) -> None:
        data = {"usage": USAGE} if usage else {}
        self.result(self.prompt_id, stopReason=stop, **data)
        self.prompt_id = None

    def tool(
        self,
        name: str,
        call_id: str,
        options: list[dict] | None = None,
        input_data: dict | None = None,
    ) -> None:
        if input_data is None:
            input_data = (
                {"command": "mkdir fixture-only", "cwd": str(self.folder)}
                if name == "Bash"
                else {"kind": "drill", "plan": "Fixture plan"}
            )
        tool = {
            "name": name,
            "toolCallId": call_id,
            "kind": "execute" if name == "Bash" else "other",
            "title": name,
            "status": "pending",
            "rawInput": input_data,
            "_meta": {"claudeCode": {"toolName": name}},
        }
        if name.startswith("mcp__"):
            tool["_meta"]["claudeCode"]["mcpServer"] = {
                "name": name.split("__")[1],
                "source": "dynamic",
            }
        self.update("tool_call", **tool)
        if options is not None:
            self.serial += 1
            request_id = f"permission-{self.serial}"
            self.requests[request_id] = tool
            self.send(
                id=request_id,
                method="session/request_permission",
                params={
                    "sessionId": self.native_id,
                    "toolCall": tool,
                    "options": options,
                },
            )

    def withdraw_permission(self, request_id: str) -> None:
        self.send(method="$/cancel_request", params={"requestId": request_id})

    def permission_reply(self, message: dict) -> None:
        tool = self.requests.pop(message["id"], None)
        if tool is None or self.prompt_id is None:
            return
        outcome = message.get("result", {}).get("outcome", {})
        if self.scenario == "withdraw-decided" and tool["toolCallId"] == "tool-1":
            self.withdraw_permission(message["id"])
        allowed = outcome.get("optionId") == ALLOW["optionId"]
        # guide-failed: the service answered the permitted guide call with a tool error.
        status = "completed" if allowed and self.scenario != "guide-failed" else "failed"
        self.update("tool_call_update", toolCallId=tool["toolCallId"], status=status)
        if self.requests or self.scenario in {"no-deny", "no-deny-ignore"}:
            return
        self.text("AFTER")
        if self.scenario == "guide-failed":
            self.text(" REPLY")
            self.update(
                "usage_update", used=8, size=1000, cost={"amount": 0.125, "currency": "USD"}
            )
        self.finish()

    def hold_descendant(self) -> None:
        self.descendant = subprocess.Popen(
            [sys.executable, "-B", "-c", _DESCENDANT, str(self.folder / DESCENDANT_LOCK)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        )
        assert self.descendant.stdout is not None
        if self.descendant.stdout.readline() != b"locked\n":
            raise RuntimeError("The fake ACP child could not start its group-reap fixture")
        self.descendant.stdout.close()

    def prompt(self, request_id: object, params: dict) -> None:
        self.prompt_id = request_id
        self.scenario = self.settings.get("scenario", params["prompt"][0]["text"])
        self.update("available_commands_update", availableCommands=[])
        if self.scenario in {"no-deny-ignore", "auth-loss-ignore"}:
            self.hold_descendant()
        if self.scenario == "stream":
            self.text("BE")
            self.text("FORE")
            self.tool("Bash", "outside")
            self.update("tool_call_update", toolCallId="outside", status="completed")
            self.text("AF")
            self.tool("mcp__macp__start_guide", "service")
            self.update("tool_call_update", toolCallId="service", status="completed")
            self.text("TER")
            for used, cost in [(36, 0.125), (50, 0.25)]:
                self.update(
                    "usage_update", used=used, size=1000, cost={"amount": cost, "currency": "USD"}
                )
            self.finish(usage=True)
        elif self.scenario in TWO_PERMISSIONS | {
            "permit",
            "no-deny",
            "no-deny-ignore",
            "guide",
            "lookalike",
        }:
            name = {
                "guide": "mcp__macp__start_guide",
                "lookalike": "mcp__macp-lookalike__start_guide",
            }.get(self.scenario, "Bash")
            can_deny = self.scenario not in {"no-deny", "no-deny-ignore"}
            options = [ALWAYS, DENY, ALLOW] if can_deny else [ALLOW, ALWAYS]
            self.tool(name, "tool-1", options)
            if self.scenario in TWO_PERMISSIONS:
                self.tool(name, "tool-2", options)
            if self.scenario == "withdraw-pending":
                first_id = next(iter(self.requests))
                self.withdraw_permission(first_id)
                self.requests.pop(first_id)
                self.update("tool_call_update", toolCallId="tool-1", status="failed")
        elif self.scenario == "guide-failed":
            # Two permitted guide calls that both end failed, as in a live Claude Code turn.
            self.tool("mcp__macp__start_guide", "tool-1", [ALWAYS, DENY, ALLOW])
            self.tool("mcp__macp__start_guide", "tool-2", [ALWAYS, DENY, ALLOW])
        elif self.scenario == "real-shape":
            # Claude Code's Bash input names no working directory.
            raw = {"command": "mkdir -p probe", "description": "Make a folder"}
            self.tool("Bash", "tool-1", [ALWAYS, DENY, ALLOW], raw)
        elif self.scenario in {"cancel-after", "cancel-ignore", "held"}:
            self.text("partial")
            self.update(
                "usage_update", used=8, size=1000, cost={"amount": 0.125, "currency": "USD"}
            )
        elif self.scenario == "cancel-before":
            pass
        elif self.scenario == "stray":
            self.text("MUST NOT APPEAR", session_id=OTHER_NATIVE_ID)
            self.text("READY")
            self.finish()
        elif self.scenario == "malformed":
            print("{bad-json", flush=True)
        elif self.scenario == "lone-surrogate":
            self.text(chr(0xD800))
        elif self.scenario == "oversized":
            self.text("x" * (2**22))
        elif self.scenario == "exit":
            raise SystemExit(17)
        elif self.scenario == "prompt-auth":
            self.error(request_id, -32000, "Authentication required")
            self.prompt_id = None
        elif self.scenario == "prompt-refused":
            self.error(request_id, 1001, "Codex process has exited")
            self.prompt_id = None
        elif self.scenario in {"prompt-auth-notify", "auth-loss-ignore"}:
            self.send(
                method="auth/status_update", params={"state": "unauthenticated", "accounts": []}
            )
        elif self.scenario == "unknown-update":
            self.update("future_annotation", value="ignore this")
            self.text("READY")
            self.finish()
        elif self.scenario == "switch-mode":
            self.update("current_mode_update", currentModeId="plan")
            self.text("READY")
            self.finish()
        elif self.scenario == "changed-mode":
            self.update("current_mode_update", currentModeId="acceptEdits")
            self.text("MUST NOT APPEAR")
            self.finish()
        else:
            self.text("READY")
            self.finish()

    @staticmethod
    def mode(mode: str, listed: tuple[str, ...] | list[str] = MODES) -> dict:
        return {
            "modes": {
                "currentModeId": mode,
                "availableModes": [
                    {"id": name, "name": name, "description": ""} for name in listed
                ],
            }
        }

    def dispatch(self, message: dict) -> None:
        method, identifier, params = (
            message.get("method"),
            message.get("id"),
            message.get("params", {}),
        )
        if method == "initialize":
            if self.settings.get("exit_on_initialize"):
                raise SystemExit(3)
            self.result(
                identifier,
                protocolVersion=1,
                agentInfo={
                    "name": "fixture",
                    "version": self.settings.get("agent_version", "0.109.0"),
                },
                authMethods=[],
                agentCapabilities={"loadSession": True, "sessionCapabilities": {"list": {}}},
            )
        elif method == "auth/status":
            auth = self.settings.get("auth", "account")
            if auth == "required":
                self.result(identifier, state="unauthenticated", accounts=[])
            else:
                self.result(
                    identifier,
                    state="authenticated",
                    accounts=[
                        {
                            "active": True,
                            "_meta": {"claudeCode": {"kind": auth, "plan": "max"}},
                        }
                    ],
                )
        elif method in {"session/new", "session/load"}:
            if method == "session/load":
                if self.settings.get("missing"):
                    self.error(identifier, -32002, "Session not found")
                    return
                self.native_id = params["sessionId"]
                if self.settings.get("replay"):
                    self.update(
                        "user_message_chunk", content={"type": "text", "text": "replayed user"}
                    )
                    self.text("replayed assistant")
            mode = self.settings.get("mode", "default")
            listed = self.settings.get("modes", MODES)
            if not self.settings.get("ignore_mode_request"):
                for option in params.get("configOptions", []):
                    if option.get("configId") == "mode" and option.get("value") in listed:
                        mode = option["value"]
            reported_id = (
                self.settings.get("load_id", self.native_id)
                if method == "session/load"
                else self.native_id
            )
            modes = {} if self.settings.get("no_modes") else self.mode(mode, listed)
            self.result(identifier, sessionId=reported_id, **modes)
        elif method in {"session/set_mode", "session/set_config_option"}:
            requested = params.get("modeId") if method == "session/set_mode" else "default"
            mode = self.settings.get("forced_mode", requested)
            self.update("current_mode_update", currentModeId=mode)
            self.result(identifier, currentModeId=mode, **self.mode(mode))
        elif method == "session/prompt":
            self.prompt(identifier, params)
        elif method == "session/cancel":
            if identifier is not None:
                self.result(identifier)
            if self.prompt_id is not None and self.scenario not in IGNORE_CANCEL:
                self.finish("cancelled")
        elif method is None:
            self.permission_reply(message)
        elif identifier is not None:
            self.error(identifier, -32601, "Method not found")

    def run(self) -> None:
        self.record(
            {
                "launch": {
                    "argv": sys.argv,
                    "cwd": str(self.folder),
                    "environment_keys": sorted(LAUNCH_ENV.intersection(os.environ)),
                    "unexpected_environment_count": len(set(os.environ) - LAUNCH_ENV),
                    "credential_present": any(
                        "TOKEN" in key or "API_KEY" in key for key in os.environ
                    ),
                }
            }
        )
        for line in sys.stdin:
            message = json.loads(line)
            self.record({"input": message})
            self.dispatch(message)


if __name__ == "__main__":
    Peer().run()
