"""Codex managed-session probe: steps X0-X4 of the exploration paper's §9.

X1 and X2 use `codex exec` with the user config ignored, hooks off, a read-only sandbox and
the probe MCP server passed by -c overrides. X3 drives `codex app-server` over stdio
JSON-RPC; it answers approval requests itself, accepting only a file change or a command
that names probe.txt inside the disposable workspace. X4 queues one message for the X1
thread while no window has it open. The interactive half of X4 is left to a person.
Paid steps run only with --live. Every subprocess has a hard timeout.
"""

import argparse
import json
import re
import subprocess
import time
from pathlib import Path

import harness

MODEL = "gpt-6-luna"
EFFORT = "low"
TIMEOUT = 240


def mcp_overrides(results: harness.Results, label: str, approval: str = "") -> list:
    command = harness.probe_server_command()
    log = results.dir / "probe-calls.jsonl"
    extra = (
        ["-c", f'mcp_servers.probe.default_tools_approval_mode="{approval}"'] if approval else []
    )
    return [
        "-c",
        f'mcp_servers.probe.command="{command[0]}"',
        "-c",
        f'mcp_servers.probe.args=["{command[1]}"]',
        "-c",
        f'mcp_servers.probe.env={{PROBE_LOG="{log}",PROBE_LABEL="{label}"}}',
        *extra,
    ]


def exec_flags() -> list:
    return [
        "--ignore-user-config",
        "--ignore-rules",
        "--disable",
        "hooks",
        "--skip-git-repo-check",
        "--json",
        "-m",
        MODEL,
        "-c",
        f'model_reasoning_effort="{EFFORT}"',
    ]


def summarize_exec(path: str) -> dict:
    events = harness.read_jsonl(Path(path))
    items = [e.get("item") or {} for e in events if e.get("type") == "item.completed"]
    started = next((e for e in events if e.get("type") == "thread.started"), {})
    done = next((e for e in events if e.get("type") == "turn.completed"), {})
    return {
        "event_types": sorted({str(e.get("type")) for e in events}),
        "thread_id": started.get("thread_id"),
        "agent_messages": [i.get("text") for i in items if i.get("type") == "agent_message"],
        "item_types": [i.get("type") for i in items],
        "mcp_calls": [
            {k: i.get(k) for k in ("server", "tool", "status", "arguments", "error")}
            for i in items
            if i.get("type") == "mcp_tool_call"
        ],
        "usage": done.get("usage"),
        "errors": [e for e in events if e.get("type") in ("error", "turn.failed")],
    }


def user_mcp_disables() -> list:
    """-c overrides that switch off the user's configured MCP servers for app-server.

    `-c mcp_servers={}` merges rather than replaces, and a server supplied by a plugin rejects
    an `enabled` override, so each candidate is validated with `codex mcp list`.
    """
    try:
        listed = json.loads(
            subprocess.run(
                ["codex", "mcp", "list", "--json"], capture_output=True, text=True, timeout=30
            ).stdout
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    names = [s["name"] for s in listed if s.get("enabled")]
    for _ in range(len(names) + 1):
        args = [a for n in names for a in ("-c", f"mcp_servers.{n}.enabled=false")]
        check = subprocess.run(
            ["codex", *args, "mcp", "list", "--json"], capture_output=True, text=True, timeout=30
        )
        if check.returncode == 0:
            return args
        bad = re.search(r"mcp_servers\.([A-Za-z0-9_-]+)", check.stderr + check.stdout)
        if not bad or bad.group(1) not in names:
            return []
        names.remove(bad.group(1))
    return []


def with_sessions(results, step_id, fn):
    before = {s.get("address") for s in harness.macp_sessions()}
    record = fn()
    record["macp_sessions_added"] = [
        {"address": s.get("address"), "title": s.get("title")}
        for s in harness.macp_sessions()
        if s.get("address") not in before
    ]
    return results.step(step_id, record)


def approval_handler(work: Path, log: list):
    def handle(method: str, params: dict):
        decision = "decline"
        if method == "item/fileChange/requestApproval":
            # The request names no paths (only itemId and an optional grantRoot); the sandbox
            # keeps the change inside the workspace, so only a wider write root is refused.
            decision = "decline" if params.get("grantRoot") else "accept"
        elif method == "item/commandExecution/requestApproval":
            command = json.dumps(params.get("command"))
            cwd = str(params.get("cwd") or "")
            if "probe.txt" in command and cwd and Path(cwd).resolve() == work.resolve():
                decision = "accept"
        elif method not in ("execCommandApproval", "applyPatchApproval"):
            log.append({"method": method, "answer": "method-not-handled"})
            return {"__error__": {"code": -32601, "message": "not handled by probe"}}
        log.append(
            {
                "method": method,
                "answer": decision,
                "params": {k: params.get(k) for k in ("command", "cwd", "reason", "grantRoot")},
            }
        )
        return {"decision": decision}

    return handle


def run_app_server(
    results: harness.Results,
    work: Path,
    env: dict,
    sandbox: str = "read-only",
    policy: str = "on-request",
) -> dict:
    transcript = results.dir / "X3.jsonrpc.jsonl"
    approvals: list = []
    argv = ["codex", "app-server", "--disable", "hooks", *user_mcp_disables()]
    started = time.time()
    client = harness.RpcClient(
        argv,
        work,
        env,
        transcript,
        jsonrpc_field=False,
        on_request=approval_handler(work, approvals),
    )
    record: dict = {
        "argv": argv,
        "cwd": str(work),
        "started": started,
        "transcript": str(transcript),
    }
    timings = {}

    def timed(name, method, params, timeout=60):
        t = time.time()
        response = client.request(method, params, timeout)
        timings[name] = round(time.time() - t, 2)
        return response

    init = timed(
        "initialize",
        "initialize",
        {
            "clientInfo": {"name": "macp-managed-probe", "version": "0.1"},
            "capabilities": {"experimentalApi": False},
        },
    )
    client.notify("initialized")
    account = timed("account_read", "account/read", {})
    acct = (account.get("result") or {}).get("account") or {}
    record["account"] = {
        "type": acct.get("type"),
        "planType": acct.get("planType"),
        "requiresOpenaiAuth": (account.get("result") or {}).get("requiresOpenaiAuth"),
        "error": account.get("error"),
    }
    limits_before = timed("rate_limits_before", "account/rateLimits/read", None)
    thread = timed(
        "thread_start",
        "thread/start",
        {"cwd": str(work), "model": MODEL, "sandbox": sandbox, "approvalPolicy": policy},
    )
    result = thread.get("result") or {}
    thread_id = (result.get("thread") or {}).get("id")
    record["thread_start"] = {
        "thread_id": thread_id,
        "error": thread.get("error"),
        **{
            k: result.get(k)
            for k in ("approvalPolicy", "sandbox", "model", "reasoningEffort", "cwd")
        },
    }
    turn = timed(
        "turn_start",
        "turn/start",
        {
            "threadId": thread_id,
            "effort": EFFORT,
            "input": [{"type": "text", "text": "Create probe.txt containing hi."}],
        },
    )
    t = time.time()
    done = client.pump_until(lambda m: m.get("method") == "turn/completed", TIMEOUT)
    timings["turn_to_completed"] = round(time.time() - t, 2)
    listing = timed("thread_list", "thread/list", {"cwd": str(work), "limit": 10})
    limits_after = timed("rate_limits_after", "account/rateLimits/read", None)
    record["exit"] = client.close()
    record["duration_s"] = round(time.time() - started, 2)
    record["timings"] = timings
    record["initialize_ok"] = "result" in init
    record["turn_start"] = {
        "error": turn.get("error"),
        "turn_status": ((turn.get("result") or {}).get("turn") or {}).get("status"),
    }
    record["turn_completed"] = harness.scrub(done.get("params")) if "method" in done else done
    record["approvals"] = approvals
    record["server_requests"] = [r.get("method") for r in client.server_requests]
    record["notification_methods"] = sorted({n.get("method") for n in client.notifications})
    items = [
        n["params"].get("item") or {}
        for n in client.notifications
        if n.get("method") == "item/completed"
    ]
    record["agent_messages"] = [i.get("text") for i in items if i.get("type") == "agentMessage"]
    record["item_types"] = [i.get("type") for i in items]
    record["token_usage"] = [
        n["params"] for n in client.notifications if n.get("method") == "thread/tokenUsage/updated"
    ][-1:]
    record["thread_list"] = [
        {"id": t.get("id"), "cwd": t.get("cwd")}
        for t in (listing.get("result") or {}).get("data") or []
    ]
    record["rate_limits"] = {
        "before": harness.scrub(limits_before.get("result")),
        "after": harness.scrub(limits_after.get("result")),
    }
    probe = work / "probe.txt"
    record["probe_txt"] = probe.read_text() if probe.exists() else None
    results.fact("X3_thread", thread_id)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="private results directory")
    parser.add_argument("--work", type=Path, required=True, help="disposable workspace")
    parser.add_argument("--steps", default="X0")
    parser.add_argument("--live", action="store_true", help="authorize the paid steps")
    parser.add_argument("--x3-sandbox", default="read-only")
    parser.add_argument("--x3-policy", default="on-request")
    parser.add_argument(
        "--mcp-approval",
        default="",
        help="default_tools_approval_mode for the probe server (auto, prompt, "
        "writes, approve); unset leaves Codex's default",
    )
    args = parser.parse_args()
    results = harness.Results(args.out, "codex")
    work = harness.make_workspace(args.work)
    env = harness.clean_env()
    for step in args.steps.split(","):
        if step == "X0":
            record = harness.run_step(results, "X0", ["codex", "login", "status"], work, env, 30)
            text = harness.redact(
                Path(record["stdout"]).read_text() + Path(record["stderr"]).read_text()
            )
            Path(record["stdout"]).write_text(text)
            record["observed"] = text.strip()
            results.step("X0", record)
        elif not args.live:
            print(f"{step}: skipped (paid; pass --live)")
        elif step == "X1":
            argv = [
                "codex",
                "-s",
                "read-only",
                "exec",
                "-C",
                str(work),
                *exec_flags(),
                *mcp_overrides(results, "X1", args.mcp_approval),
                "Reply READY, then call the probe ping tool.",
            ]

            def x1():
                record = harness.run_step(results, "X1", argv, work, env, TIMEOUT)
                record["observed"] = summarize_exec(record["stdout"])
                record["probe_calls"] = [
                    c
                    for c in harness.read_jsonl(results.dir / "probe-calls.jsonl")
                    if c.get("label") == "X1"
                ]
                return record

            record = with_sessions(results, "X1", x1)
            results.fact("T", record["observed"]["thread_id"])
        elif step == "X2":
            thread = results.data["facts"]["T"]
            argv = [
                "codex",
                "-s",
                "read-only",
                "exec",
                "resume",
                *exec_flags(),
                *mcp_overrides(results, "X2", args.mcp_approval),
                thread,
                "Which word did you reply with?",
            ]

            def x2():
                record = harness.run_step(results, "X2", argv, work, env, TIMEOUT)
                record["observed"] = summarize_exec(record["stdout"])
                return record

            with_sessions(results, "X2", x2)
        elif step == "X3":
            with_sessions(
                results,
                "X3",
                lambda: run_app_server(results, work, env, args.x3_sandbox, args.x3_policy),
            )
        elif step == "X4":
            thread = results.data["facts"]["T"]
            argv = [
                "codex",
                "queue",
                "--thread",
                thread,
                "--message",
                "Reply QUEUED.",
                "--resume",
                "-C",
                str(work),
            ]
            with_sessions(
                results, "X4", lambda: harness.run_step(results, "X4", argv, work, env, 120)
            )
        else:
            print(f"{step}: unknown step")
    print(results.path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
