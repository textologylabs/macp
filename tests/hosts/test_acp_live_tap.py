"""Offline tests for the live harness's ACP tap, against a scripted agent. No vendor runs."""

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_MODULE = Path(__file__).parent / "acp_live" / "acp_tap.py"
_SPEC = importlib.util.spec_from_file_location("acp_live_tap", _MODULE)
tap = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tap)

# Answers every request with a bare stopReason, so nothing it reads comes back.
_AGENT = """
import json, sys
for line in sys.stdin:
    frame = json.loads(line)
    reply = {"jsonrpc": "2.0", "id": frame["id"], "result": {"stopReason": "end_turn"}}
    if frame["method"] == "initialize":
        reply["result"] = {"authMethods": [{"id": "one"}, {"id": "two"}]}
    print(json.dumps(reply), flush=True)
"""
_SECRET = "agent-ops-credential-value"
_NONCE = "0123456789abcdef0123456789abcdef"


def _start(folder, budget):
    return subprocess.Popen(
        [sys.executable, "-I", "-B", str(_MODULE), str(folder), str(budget)]
        + [sys.executable, "-c", _AGENT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )


def _request(process, request_id, method, params):
    frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    process.stdin.write((json.dumps(frame) + "\n").encode())
    process.stdin.flush()
    return process.stdout.readline()


def _records(folder):
    return [json.loads(line) for line in (folder / tap.FRAMES).read_text().splitlines()]


def test_tap_relays_records_without_secrets_and_spends_the_budget_once(tmp_path):
    process = _start(tmp_path, 1)
    servers = [{"name": "macp", "env": [{"name": "TOKEN", "value": _SECRET}]}]
    assert json.loads(_request(process, 1, "initialize", {}))["id"] == 1
    assert json.loads(_request(process, 2, "session/new", {"mcpServers": servers}))["id"] == 2
    prompt = {"sessionId": "native", "prompt": [{"type": "text", "text": "private prompt"}]}
    assert json.loads(_request(process, 3, "session/prompt", prompt))["id"] == 3
    assert _request(process, 4, "session/prompt", prompt) == b""
    assert process.wait(timeout=10) == 1
    text = (tmp_path / tap.FRAMES).read_text()
    assert _SECRET not in text and "private prompt" not in text
    records = _records(tmp_path)
    assert set(records[0]["start"]) == {"ppid", "pgid", "tmpdir"}
    assert records[1]["spawned"] is True
    assert [record.get("reply") for record in records if record.get("dir") == "out"] == [
        "initialize",
        "session/new",
        "session/prompt",
    ]
    assert next(r for r in records if r.get("reply") == "initialize")["authMethods"] == 2
    assert [r.get("forbidden") for r in records if r.get("method") == "session/prompt"] == [
        False,
        False,
    ]
    assert records[-1]["refused"] == "budget"
    assert tap.prompts(tmp_path) == 1


def test_tap_refuses_a_prompt_that_carries_a_forbidden_value(tmp_path):
    digest = hashlib.sha256(_NONCE.encode()).hexdigest()
    (tmp_path / tap.FORBIDDEN).write_text(digest + "\n")
    process = _start(tmp_path, 2)
    prompt = {"prompt": [{"type": "text", "text": f"recall ab{_NONCE}cd"}]}
    assert _request(process, 1, "session/prompt", prompt) == b""
    assert process.wait(timeout=10) == 1
    assert _records(tmp_path)[-1]["refused"] == "forbidden"
    assert tap.prompts(tmp_path) == 0
