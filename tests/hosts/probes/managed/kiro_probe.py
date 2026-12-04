"""Kiro managed-session probe over the Agent Client Protocol: steps K0-K2 of §9.

Runs `kiro-cli acp` with a disposable KIRO_HOME (empty settings and MCP lists), hands the
probe MCP server to session/new and session/load, and answers session/request_permission
itself: it selects an allow option only for a request that names probe.txt or the probe
server, and a reject option otherwise. K3 (opening the session in Kiro's own window) needs
a person and is printed as an instruction. Paid steps run only with --live.
"""

import argparse
import json
import time
from pathlib import Path

import harness

MODEL = "qwen3-coder-next"
TIMEOUT = 240


def kiro_env(home: Path) -> dict:
    (home / "settings").mkdir(parents=True, exist_ok=True)
    for name, body in (("cli.json", {}), ("mcp.json", {"mcpServers": {}})):
        path = home / "settings" / name
        if not path.exists():
            path.write_text(json.dumps(body))
    return harness.clean_env(
        {"KIRO_HOME": str(home), "KIRO_DISABLE_TELEMETRY": "1", "KIRO_NO_AUTO_UPDATE": "1"}
    )


def mcp_servers(results: harness.Results, label: str) -> list:
    command = harness.probe_server_command()
    return [
        {
            "name": "probe",
            "command": command[0],
            "args": command[1:],
            "env": [
                {"name": "PROBE_LOG", "value": str(results.dir / "probe-calls.jsonl")},
                {"name": "PROBE_LABEL", "value": label},
            ],
        }
    ]


def choose(params: dict) -> dict:
    """Answer a session/request_permission with an option the agent offered."""
    # V3 puts only toolCallId, status and title in toolCall; the file and capability are in
    # _meta.kiro (toolId, consent.capability, consent.resource).
    options = params.get("options") or []
    call = params.get("toolCall") or {}
    kiro = (params.get("_meta") or {}).get("kiro") or {}
    capability = (kiro.get("consent") or {}).get("capability") or kiro.get("toolId")
    resource = str((kiro.get("consent") or {}).get("resource") or "")
    edit = capability == "fs_write" and resource.rsplit("/", 1)[-1] == "probe.txt"
    ping = "@probe/ping" in str(call.get("title")) or capability in ("@probe/ping", "probe/ping")
    wanted = ("allow_once",) if (edit or ping) else ()
    kinds = wanted or ("reject_once", "reject_always")
    for kind in kinds:
        for option in options:
            if option.get("kind") == kind:
                return {"outcome": {"outcome": "selected", "optionId": option.get("optionId")}}
    return {"outcome": {"outcome": "cancelled"}}


def handler(log: list):
    def handle(method: str, params: dict):
        if method == "session/request_permission":
            answer = choose(params)
            log.append(
                {
                    "method": method,
                    "toolCall": params.get("toolCall"),
                    "options": [
                        (o.get("optionId"), o.get("kind")) for o in params.get("options") or []
                    ],
                    "answer": answer,
                }
            )
            return answer
        log.append({"method": method, "answer": "method-not-handled"})
        return {"__error__": {"code": -32601, "message": "not handled by probe"}}

    return handle


def summarize(client: harness.RpcClient) -> dict:
    updates = [
        n.get("params") or {} for n in client.notifications if n.get("method") == "session/update"
    ]
    kinds, text, tools, meta = [], [], [], []
    for u in updates:
        update = u.get("update") or {}
        kind = update.get("sessionUpdate")
        kinds.append(kind)
        replay = ((update.get("_meta") or {}).get("kiro") or {}).get("replay")
        if kind == "agent_message_chunk" and not replay:
            text.append((update.get("content") or {}).get("text") or "")
        elif kind in ("tool_call", "tool_call_update"):
            tools.append({k: update.get(k) for k in ("toolCallId", "title", "kind", "status")})
        elif kind == "session_info_update":
            meta.append(harness.scrub(update))
    return {
        "update_kinds": sorted({str(k) for k in kinds}),
        "replayed_updates": sum(
            1
            for u in updates
            if (((u.get("update") or {}).get("_meta") or {}).get("kiro") or {}).get("replay")
        ),
        "agent_text": "".join(text),
        "tool_updates": tools,
        "info_updates": meta[-4:],
        "other_notifications": sorted(
            {n.get("method") for n in client.notifications if n.get("method") != "session/update"}
        ),
    }


def acp_turn(
    results: harness.Results,
    step: str,
    work: Path,
    env: dict,
    engine: str,
    prompt: str,
    load: str | None = None,
) -> dict:
    transcript = results.dir / f"{step}.jsonrpc.jsonl"
    permissions: list = []
    argv = ["kiro-cli", "acp", "--agent-engine", engine]
    started = time.time()
    client = harness.RpcClient(
        argv, work, env, transcript, jsonrpc_field=True, on_request=handler(permissions)
    )
    timings = {}

    def timed(name, method, params, timeout=90):
        t = time.time()
        response = client.request(method, params, timeout)
        timings[name] = round(time.time() - t, 2)
        return response

    init = timed(
        "initialize",
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "macp-managed-probe", "version": "0.1"},
        },
    )
    agent = init.get("result") or {}
    servers = mcp_servers(results, step)
    if load:
        opened = timed(
            "session_load",
            "session/load",
            {"sessionId": load, "cwd": str(work), "mcpServers": servers},
        )
        session = load
    else:
        opened = timed(
            "session_new",
            "session/new",
            {"cwd": str(work), "mcpServers": servers, "_meta": {"kiro": {"modelId": MODEL}}},
        )
        session = (opened.get("result") or {}).get("sessionId")
    replayed = len(client.notifications)
    answer = timed(
        "session_prompt",
        "session/prompt",
        {"sessionId": session, "prompt": [{"type": "text", "text": prompt}]},
        TIMEOUT,
    )
    extensions = ((agent.get("agentCapabilities") or {}).get("_meta") or {}).get("kiro", {}).get(
        "extensionMethods"
    ) or []
    usage = (
        timed("usage", "_kiro/account/getUsage", {})
        if "_kiro/account/getUsage" in extensions
        else None
    )
    exit_code = client.close()
    probe = work / "probe.txt"
    opened_result = opened.get("result") or {}
    return {
        "argv": argv,
        "cwd": str(work),
        "started": started,
        "duration_s": round(time.time() - started, 2),
        "exit": exit_code,
        "transcript": str(transcript),
        "timings": timings,
        "initialize": {
            "protocolVersion": agent.get("protocolVersion"),
            "agentCapabilities": harness.scrub(agent.get("agentCapabilities")),
            "authMethods": [m.get("id") for m in agent.get("authMethods") or []],
            "error": init.get("error"),
        },
        "session_id": session,
        "open": {
            "error": opened.get("error"),
            "keys": sorted(opened_result.keys()),
            "models": harness.scrub(opened_result.get("models")),
            "configOptions": [
                {k: o.get(k) for k in ("id", "currentValue")}
                for o in opened_result.get("configOptions") or []
            ],
        },
        "notifications_before_prompt": replayed,
        "prompt_result": answer.get("result"),
        "prompt_error": answer.get("error"),
        "prompt_timeout": answer.get("timeout"),
        "permissions": permissions,
        "observed": summarize(client),
        "probe_calls": [
            c
            for c in harness.read_jsonl(results.dir / "probe-calls.jsonl")
            if c.get("label") == step
        ],
        "probe_txt": probe.read_text() if probe.exists() else None,
        "usage": harness.scrub(usage.get("result")) if usage else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="private results directory")
    parser.add_argument("--work", type=Path, required=True, help="disposable workspace")
    parser.add_argument("--kiro-home", type=Path, required=True, help="disposable KIRO_HOME")
    parser.add_argument("--engine", default="v3", choices=["v2", "v3"])
    parser.add_argument("--steps", default="K0")
    parser.add_argument("--live", action="store_true", help="authorize the paid steps")
    args = parser.parse_args()
    results = harness.Results(args.out, "kiro")
    work = harness.make_workspace(args.work)
    env = kiro_env(args.kiro_home)
    for step in args.steps.split(","):
        sid = f"{step}-{args.engine}"
        if step == "K0":
            record = harness.run_step(results, "K0", ["kiro-cli", "whoami"], work, env, 30)
            text = harness.redact(Path(record["stdout"]).read_text())
            Path(record["stdout"]).write_text(text)
            record["observed"] = text.strip()
            results.step("K0", record)
        elif step == "Klist":
            # Free: no prompt is sent. Lists sessions for the workspace through ACP.
            transcript = results.dir / f"Klist-{args.engine}.jsonrpc.jsonl"
            client = harness.RpcClient(
                ["kiro-cli", "acp", "--agent-engine", args.engine],
                work,
                env,
                transcript,
                on_request=handler([]),
            )
            client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                },
            )
            listed = client.request("session/list", {"cwd": str(work)})
            client.close()
            sessions = (listed.get("result") or {}).get("sessions") or []
            results.step(
                f"Klist-{args.engine}",
                {
                    "error": listed.get("error"),
                    "count": len(sessions),
                    "sessions": [
                        {k: s.get(k) for k in ("sessionId", "cwd", "title", "updatedAt")}
                        for s in sessions
                    ],
                },
            )
        elif not args.live:
            print(f"{step}: skipped (paid; pass --live)")
        elif step == "K1":
            record = acp_turn(
                results,
                sid,
                work,
                env,
                args.engine,
                "Reply READY, call the probe ping tool, then create probe.txt containing hi.",
            )
            results.step(sid, record)
            results.fact(f"S-{args.engine}", record["session_id"])
        elif step == "K2":
            # One turn checks both context and an allowed write, to stay inside the turn budget.
            record = acp_turn(
                results,
                sid,
                work,
                env,
                args.engine,
                "Which word did you reply with? Then create probe.txt containing hi.",
                load=results.data["facts"][f"S-{args.engine}"],
            )
            results.step(sid, record)
        else:
            print(f"{step}: unknown step")
    print(results.path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
