"""Relay one ACP agent's standard streams and record the frames the live checks read.

The live provider package launches the agent through this tap, so the connector
process starts it exactly as it starts any agent. The tap forwards every line
unchanged after recording it, enforces the case's prompt budget across every agent
process of the run, and refuses a prompt that contains a forbidden value.

    python -I -B acp_tap.py <tap folder> <budget> <agent executable> [arguments...]

Records omit prompt text, agent message text, MCP server descriptors and account
replies, so the Agent Ops credential and the recovery code never reach the file.
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

FRAMES = "frames.jsonl"
PROMPTS = "prompts"
FORBIDDEN = "forbidden"
_HEX = re.compile(r"[0-9a-f]{32,}")
_TOOL_KEYS = ("toolCallId", "status", "kind", "title", "name", "rawInput", "rawOutput", "content")


def _locked(folder, name):
    handle = open(folder / f"{name}.lock", "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def record(folder, entry):
    """Append one entry under a lock, so concurrent taps keep whole lines in order."""
    entry = {"pid": os.getpid(), "t": time.monotonic(), **entry}
    data = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
    with _locked(folder, FRAMES):
        with open(folder / FRAMES, "ab") as output:
            output.write(data)


def prompts(folder):
    try:
        return int((folder / PROMPTS).read_text(encoding="ascii"))
    except FileNotFoundError:
        return 0


def take_prompt(folder, budget):
    """Count one prompt against the run's budget. False once the budget is spent."""
    with _locked(folder, PROMPTS):
        used = prompts(folder)
        if used >= budget:
            return False
        staged = folder / f"{PROMPTS}.next"
        staged.write_text(str(used + 1), encoding="ascii")
        os.replace(staged, folder / PROMPTS)
        return True


def forbidden(folder, value):
    """Whether any 32-character hex window of the prompt hashes to a forbidden digest."""
    try:
        digests = set((folder / FORBIDDEN).read_text(encoding="ascii").split())
    except FileNotFoundError:
        return False
    for match in _HEX.finditer(json.dumps(value)):
        run = match[0]
        for start in range(len(run) - 31):
            if hashlib.sha256(run[start : start + 32].encode()).hexdigest() in digests:
                return True
    return False


def _object(value):
    return value if isinstance(value, dict) else {}


def summary(frame, direction, methods):
    """The recorded view of one frame. Requests are matched to their responses by id."""
    if not isinstance(frame, dict):
        return {"dir": direction, "invalid": True}
    method, params = frame.get("method"), _object(frame.get("params"))
    entry = {"dir": direction, "id": frame.get("id"), "method": method}
    if method is None:
        entry["reply"] = methods.pop((direction, frame.get("id")), None)
        result = frame.get("result")
        if isinstance(result, dict):
            entry["result"] = {
                key: result[key]
                for key in ("stopReason", "outcome", "sessionId")
                if isinstance(result.get(key), (str, dict))
            }
            if isinstance(result.get("authMethods"), list):
                entry["authMethods"] = len(result["authMethods"])
        if isinstance(frame.get("error"), dict):
            code = frame["error"].get("code")
            entry["error"] = code if isinstance(code, int) else 0
        return entry
    if "id" in frame:
        # A response travels the other way.
        methods[("in" if direction == "out" else "out", frame["id"])] = method
    if method == "session/request_permission":
        entry["params"] = {key: params.get(key) for key in ("toolCall", "options")}
    elif method == "session/update":
        update = _object(params.get("update"))
        entry["update"] = update.get("sessionUpdate")
        if isinstance(update.get("toolCallId"), str):
            entry["params"] = {
                "update": {
                    **{key: update[key] for key in _TOOL_KEYS if key in update},
                    "_meta": update.get("_meta"),
                }
            }
    elif method == "session/load":
        entry["sessionId"] = params.get("sessionId")
    return entry


def _decode(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def main(argv):
    folder, budget, command = Path(argv[1]), int(argv[2]), argv[3:]
    record(
        folder,
        {
            "start": {
                "ppid": os.getppid(),
                "pgid": os.getpgrp(),
                "tmpdir": os.environ.get("TMPDIR"),
            }
        },
    )
    try:
        # The agent stays in the tap's process group, so the host reaps both together.
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    except OSError:
        record(folder, {"spawned": False})
        return 127
    record(folder, {"spawned": True})
    methods = {}

    def refuse(reason):
        record(folder, {"refused": reason})
        child.kill()
        os._exit(1)

    def inbound():
        try:
            for line in sys.stdin.buffer:
                frame = _decode(line)
                entry = summary(frame, "in", methods)
                if entry.get("method") == "session/prompt":
                    entry["forbidden"] = forbidden(folder, _object(frame).get("params"))
                    if entry["forbidden"]:
                        record(folder, entry)
                        refuse("forbidden")
                    if not take_prompt(folder, budget):
                        record(folder, entry)
                        refuse("budget")
                record(folder, entry)
                child.stdin.write(line)
                child.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass
        finally:
            try:
                child.stdin.close()
            except OSError:
                pass

    threading.Thread(target=inbound, daemon=True).start()
    try:
        for line in child.stdout:
            record(folder, summary(_decode(line), "out", methods))
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
    except BrokenPipeError:
        child.kill()
    code = child.wait()
    record(folder, {"exit": code})
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
