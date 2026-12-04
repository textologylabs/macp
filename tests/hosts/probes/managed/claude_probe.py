"""Claude Code managed-session probe: steps C0-C3, C6 and C7 of the exploration paper's §9.

C4 and C5 need a person at a terminal and are printed as instructions, never driven.
Paid steps run only with --live. Every subprocess has a hard timeout.
"""

import argparse
import json
import subprocess
import time
import uuid
from pathlib import Path

import harness

MODEL = "haiku"
BUDGET = "0.05"
TIMEOUT = 180
AUTH_FIELDS = ("loggedIn", "authMethod", "apiProvider", "subscriptionType")


def mcp_config(results: harness.Results, label: str, permit: str) -> Path:
    path = results.dir / f"probe-mcp-{label}.json"
    env = {
        "PROBE_LOG": str(results.dir / "probe-calls.jsonl"),
        "PROBE_LABEL": label,
        "PROBE_PERMIT": permit,
    }
    command = harness.probe_server_command()
    path.write_text(
        json.dumps(
            {"mcpServers": {"probe": {"command": command[0], "args": command[1:], "env": env}}}
        )
    )
    return path


def summarize_stream(path: str) -> dict:
    """Pull what §9 asks to observe out of a stream-json (or json) run."""
    events = harness.read_jsonl(Path(path))
    if len(events) == 1 and events[0].get("type") == "result":
        pass
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    tool_uses = []
    for e in events:
        if e.get("type") == "assistant":
            for block in (e.get("message") or {}).get("content") or []:
                if block.get("type") == "tool_use":
                    tool_uses.append({"name": block.get("name"), "input": block.get("input")})
    hooks = [
        {k: e.get(k) for k in ("subtype", "hook_name", "hook_event", "exit_code", "outcome")}
        for e in events
        if e.get("type") == "system" and "hook" in str(e.get("subtype"))
    ]
    return {
        "event_types": sorted({f"{e.get('type')}/{e.get('subtype', '')}" for e in events}),
        "init_session_id": init.get("session_id"),
        "init_model": init.get("model"),
        "init_permission_mode": init.get("permissionMode"),
        "init_api_key_source": init.get("apiKeySource"),
        "init_mcp_servers": init.get("mcp_servers"),
        "init_tool_count": len(init.get("tools") or []),
        "init_probe_tools": [t for t in init.get("tools") or [] if "probe" in t],
        "tool_uses": tool_uses,
        "hook_events": hooks,
        "result_subtype": result.get("subtype"),
        "result_is_error": result.get("is_error"),
        "result_text": result.get("result"),
        "result_session_id": result.get("session_id"),
        "total_cost_usd": result.get("total_cost_usd"),
        "num_turns": result.get("num_turns"),
        "duration_ms": result.get("duration_ms"),
        "permission_denials": result.get("permission_denials"),
        "usage": result.get("usage"),
        "errors": result.get("errors"),
    }


def calls_for(results: harness.Results, label: str) -> list:
    return [
        c for c in harness.read_jsonl(results.dir / "probe-calls.jsonl") if c.get("label") == label
    ]


def with_sessions(results, step_id, fn):
    """Run fn() and record which MACP registrations appeared while it ran."""
    before = {s.get("address") for s in harness.macp_sessions()}
    record = fn()
    after = harness.macp_sessions()
    new = [s for s in after if s.get("address") not in before]
    record["macp_sessions_added"] = [
        {"address": s.get("address"), "title": s.get("title"), "status": s.get("status")}
        for s in new
    ]
    return results.step(step_id, record)


def paid(results, step_id, argv, work, env, label, timeout=TIMEOUT):
    def go():
        record = harness.run_step(results, step_id, argv, work, env, timeout)
        record["observed"] = summarize_stream(record["stdout"])
        record["probe_calls"] = calls_for(results, label)
        record["probe_txt"] = (
            (work / "probe.txt").read_text() if (work / "probe.txt").exists() else None
        )
        return record

    return with_sessions(results, step_id, go)


def background_session(short: str, work: Path, env: dict) -> str | None:
    """Full session id of the background session whose short id `claude --bg` printed."""
    try:
        out = subprocess.run(
            ["claude", "agents", "--json", "--all"],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
        agents = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return next(
        (a.get("sessionId") for a in agents if short and str(a.get("id", "")).startswith(short)),
        None,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="private results directory")
    parser.add_argument("--work", type=Path, required=True, help="disposable workspace")
    parser.add_argument("--steps", default="C0,C6,C1,C2,C3deny,C3allow,C6b")
    parser.add_argument("--live", action="store_true", help="authorize the paid steps")
    parser.add_argument(
        "--settings-isolation",
        default="",
        help="extra flag for a second attempt, e.g. '--setting-sources=project,local'",
    )
    parser.add_argument("--prompt", default="", help="replace the step's prompt (C1, C2)")
    parser.add_argument(
        "--budget", default=BUDGET, help="--max-budget-usd per run (raise it for a cold cache)"
    )
    args = parser.parse_args()
    results = harness.Results(args.out, "claude")
    work = harness.make_workspace(args.work)
    env = harness.clean_env()
    session = results.data["facts"].get("U") or str(uuid.uuid4())
    results.fact("U", session)
    stream = ["--output-format", "stream-json", "--verbose", "--include-hook-events"]
    caps = ["--model", MODEL, "--max-budget-usd", args.budget]
    extra = [args.settings_isolation] if args.settings_isolation else []

    def m(label, permit="deny"):
        return ["--mcp-config", str(mcp_config(results, label, permit)), "--strict-mcp-config"]

    for step in args.steps.split(","):
        if step == "C0":
            record = harness.run_step(results, "C0", ["claude", "auth", "status"], work, env, 30)
            raw = Path(record["stdout"]).read_text()
            try:
                status = {k: v for k, v in json.loads(raw).items() if k in AUTH_FIELDS}
            except ValueError:
                status = {"unparsed": True}
            Path(record["stdout"]).write_text(json.dumps(status))  # keep no account details
            record["observed"] = status
            results.step("C0", record)
            results.fact("auth", status)
        elif step in ("C6", "C6b"):
            record = harness.run_step(
                results, step, ["claude", "agents", "--json", "--all"], work, env, 30
            )
            try:
                agents = json.loads(Path(record["stdout"]).read_text())
            except ValueError:
                agents = []
            record["observed"] = {
                "count": len(agents),
                "probe_sessions": [
                    {k: a.get(k) for k in ("sessionId", "kind", "status", "cwd")}
                    for a in agents
                    if str(a.get("cwd", "")).startswith(str(work.resolve().parent))
                ],
            }
            results.step(step, record)
        elif not args.live:
            print(f"{step}: skipped (paid; pass --live)")
            continue
        elif step == "C1":
            prompt = args.prompt or 'Reply READY, then call mcp__probe__ping with {"n":1}.'
            argv = [
                "claude",
                "-p",
                prompt,
                "--session-id",
                session,
                *caps,
                *stream,
                *m("C1"),
                "--allowedTools",
                "mcp__probe__ping",
                *extra,
            ]
            paid(results, "C1", argv, work, env, "C1")
        elif step == "C2":
            argv = [
                "claude",
                "-p",
                args.prompt or "Which word did you reply with?",
                "--resume",
                session,
                *caps,
                *stream,
                *m("C2"),
                *extra,
            ]
            paid(results, "C2", argv, work, env, "C2")
        elif step in ("C3deny", "C3allow"):
            permit = "allow" if step == "C3allow" else "deny"
            argv = [
                "claude",
                "-p",
                "Create probe.txt containing hi.",
                "--resume",
                session,
                *caps,
                *stream,
                *m(step, permit),
                "--permission-prompt-tool",
                "mcp__probe__permit",
                *extra,
            ]
            paid(results, step, argv, work, env, step)
        elif step == "C7":
            # --bg assigns its own id (it ignores --session-id with a warning), so none is passed.
            argv = [
                "claude",
                "--bg",
                'Reply READY, then call mcp__probe__ping with {"n":7}.',
                "--model",
                MODEL,
                *m("C7"),
                "--allowedTools",
                "mcp__probe__ping",
            ]
            record = with_sessions(
                results, "C7", lambda: harness.run_step(results, "C7", argv, work, env, 60)
            )
            short = (
                Path(record["stdout"]).read_text().split("·")[-1].split()[0]
                if "·" in Path(record["stdout"]).read_text()
                else ""
            )
            results.fact("U2", background_session(short, work, env))
            time.sleep(20)
            record["probe_calls"] = calls_for(results, "C7")
            results.step("C7", record)
        elif step == "C7b":
            session2 = results.data["facts"]["U2"]
            argv = [
                "claude",
                "--resume",
                session2,
                "--bg",
                "Reply AGAIN.",
                "--model",
                MODEL,
                *m("C7b"),
            ]
            with_sessions(
                results, "C7b", lambda: harness.run_step(results, "C7b", argv, work, env, 60)
            )
        else:
            print(f"{step}: unknown step")
    print(results.path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
