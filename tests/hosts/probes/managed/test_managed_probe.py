import json
import subprocess
import sys

import harness
import probe_mcp


def converse(messages, env):
    proc = subprocess.run(
        [sys.executable, str(harness.PROBE_SERVER)],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=True,
    )
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def test_server_lists_calls_and_logs(tmp_path):
    log = tmp_path / "calls.jsonl"
    env = {"PROBE_LOG": str(log), "PROBE_LABEL": "t", "PROBE_PERMIT": "allow", "PATH": ""}
    replies = converse(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ping", "arguments": {"n": 1}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "permit", "arguments": {"tool_name": "Write", "input": {}}},
            },
        ],
        env,
    )
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {"ping", "permit"}
    assert replies[2]["result"]["content"][0]["text"] == "pong 1"
    permit = replies[3]["result"]
    assert "structuredContent" not in permit
    assert json.loads(permit["content"][0]["text"]) == {"behavior": "allow"}
    logged = harness.read_jsonl(log)
    assert [(c["tool"], c["label"]) for c in logged] == [("ping", "t"), ("permit", "t")]


def test_permit_never_allows_other_tools():
    allow = {"PROBE_PERMIT": "allow"}
    assert probe_mcp.permit_decision({"tool_name": "Bash"}, allow)["behavior"] == "deny"
    assert probe_mcp.permit_decision({"tool_name": "Edit"}, allow) == {"behavior": "allow"}
    deny = probe_mcp.permit_decision({"tool_name": "Write"}, {"PROBE_PERMIT": "deny"})
    assert deny["behavior"] == "deny" and deny["message"]
    assert probe_mcp.permit_decision({"tool_name": "Write"}, {})["behavior"] == "deny"


def test_redact():
    text = "/home/x/w 3f2504e0-4f89-11d3-9a0c-0305e82c3301 a.b@example.com"
    assert harness.redact(text, home="/home/x") == "~/w 3f2504e0 <email>"


def test_clean_env_drops_outer_session(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x")
    monkeypatch.setenv("CLAUDECODE", "1")
    env = harness.clean_env({"A": "1"})
    assert "CLAUDE_CODE_SESSION_ID" not in env and "CLAUDECODE" not in env and env["A"] == "1"


OPTIONS = [
    {"optionId": "accept", "kind": "allow_once"},
    {"optionId": "reject", "kind": "reject_once"},
]


def kiro_request(capability, resource, title="Write File"):
    consent = {"capability": capability, "resource": resource}
    return {
        "toolCall": {"title": title},
        "options": OPTIONS,
        "_meta": {"kiro": {"toolId": capability, "consent": consent}},
    }


def test_kiro_choice_allows_only_probe_write_and_ping():
    import kiro_probe

    def picked(request):
        return kiro_probe.choose(request)["outcome"].get("optionId")

    assert picked(kiro_request("fs_write", "probe.txt")) == "accept"
    assert picked(kiro_request("fs_write", "other.txt")) == "reject"
    assert picked(kiro_request("execute_bash", "echo hi > probe.txt")) == "reject"
    assert picked({"toolCall": {"title": "@probe/ping"}, "options": OPTIONS}) == "accept"
    assert kiro_probe.choose({"toolCall": {}, "options": []}) == {
        "outcome": {"outcome": "cancelled"}
    }


def test_codex_approvals_accept_only_probe_in_workspace(tmp_path):
    import codex_probe

    log = []
    handle = codex_probe.approval_handler(tmp_path, log)
    command = "/bin/zsh -lc \"printf 'hi' > probe.txt\""
    approve = "item/commandExecution/requestApproval"
    assert handle(approve, {"command": command, "cwd": str(tmp_path)}) == {"decision": "accept"}
    elsewhere = str(tmp_path) + "-typo"
    assert handle(approve, {"command": command, "cwd": elsewhere})["decision"] == "decline"
    assert handle(approve, {"command": "rm -rf x", "cwd": str(tmp_path)})["decision"] == "decline"
    assert handle("item/fileChange/requestApproval", {}) == {"decision": "accept"}
    wider = {"grantRoot": "/"}
    assert handle("item/fileChange/requestApproval", wider) == {"decision": "decline"}
    assert "__error__" in handle("item/tool/requestUserInput", {})
