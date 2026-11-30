"""Run offline host discovery or an explicitly authorized disposable CLI probe."""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

VERSIONS = {"codex": "0.172.0", "claude": "2.1.263", "kiro-cli": "2.21.4"}
HELP_FLAGS = {
    "codex": [
        (["exec", "--help"], ["--json", "--ignore-user-config", "--ignore-rules"]),
        (["exec", "resume", "--help"], ["[SESSION_ID]", "--json", "--ignore-user-config"]),
    ],
    "claude": [
        (["--help"], ["--bare", "--strict-mcp-config", "--tools", "--session-id", "--resume"]),
    ],
    "kiro-cli": [
        (["chat", "--help"], ["--resume-id", "--no-interactive", "stream-json"]),
    ],
}
KEYS = {"codex": "CODEX_API_KEY", "claude": "ANTHROPIC_API_KEY"}


class ProbeError(Exception):
    """The arguments are fixed public status codes, never provider output."""


def invoke(argv: list[str], cwd: Path, env: dict[str, str], timeout: int = 90) -> str:
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProbeError("provider-timeout") from None
    except OSError:
        raise ProbeError("provider-launch-failed") from None
    if result.returncode != 0:
        raise ProbeError("provider-exit-failed")
    return result.stdout.decode("utf-8", errors="replace")


def discover(host: str, binary: str, cwd: Path, env: dict[str, str]) -> dict[str, object]:
    version_text = invoke([binary, "--version"], cwd, env, timeout=10)
    version_match = re.search(r"\b\d+\.\d+\.\d+\b", version_text)
    advertised = []
    for args, flags in HELP_FLAGS[host]:
        help_text = invoke([binary, *args], cwd, env, timeout=10)
        advertised.append(all(flag in help_text for flag in flags))
    return {
        "version": version_match.group() if version_match else None,
        "advertised_flags": all(advertised),
    }


def native_uuid(value: object) -> UUID:
    if isinstance(value, str):
        try:
            identifier = UUID(value)
            if str(identifier) == value.lower() and identifier.int:
                return identifier
        except ValueError:
            pass
    raise ProbeError("invalid-native-id")


def _json_object(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except ValueError:
        raise ProbeError("invalid-provider-output") from None
    if not isinstance(value, dict):
        raise ProbeError("invalid-provider-output")
    return value


def codex_reply(raw: str, answer: str) -> UUID:
    records = [_json_object(line) for line in raw.splitlines() if line.strip()]
    ids, replies, turn_events = [], [], []
    for event in records:
        event_type = event.get("type")
        if event_type == "thread.started":
            if turn_events:
                raise ProbeError("invalid-reply-order")
            ids.append(native_uuid(event.get("thread_id")))
        elif event_type in {"turn.started", "turn.completed"}:
            turn_events.append(event_type)
        elif event_type in {"item.started", "item.updated", "item.completed"}:
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in {"agent_message", "reasoning"}:
                raise ProbeError("unexpected-host-item")
            if item["type"] == "agent_message" and event_type == "item.completed":
                if turn_events != ["turn.started"]:
                    raise ProbeError("invalid-reply-order")
                replies.append(item.get("text"))
        else:
            raise ProbeError("unexpected-host-event")
    if len(ids) != 1 or turn_events != ["turn.started", "turn.completed"] or replies != [answer]:
        raise ProbeError("unverified-reply")
    return ids[0]


def claude_reply(raw: str, answer: str) -> UUID:
    result = _json_object(raw)
    if (
        result.get("type") != "result"
        or result.get("subtype") != "success"
        or result.get("is_error") is not False
        or result.get("num_turns") != 1
        or result.get("result") != answer
    ):
        raise ProbeError("unverified-reply")
    return native_uuid(result.get("session_id"))


def commands(host: str, binary: str) -> tuple[list[str], Callable[[str, str], UUID]]:
    if host == "codex":
        return [binary, "-s", "read-only", "-a", "never", "exec"], codex_reply
    return [
        binary,
        "--bare",
        "--safe-mode",
        "--no-chrome",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--tools",
        "",
        "--print",
        "--output-format",
        "json",
        "--max-budget-usd",
        "0.02",
        "--model",
        "haiku",
    ], claude_reply


def round_trip(host: str, binary: str, cwd: Path, env: dict[str, str]) -> None:
    nonce = uuid4().hex
    fresh_prompt = (
        f"Remember the code {nonce} for the next message. "
        f"Use no tools. Reply with exactly READY {nonce}"
    )
    resume_prompt = (
        "Use no tools. Reply with exactly RESUMED followed by a space and the remembered code."
    )
    base, verify = commands(host, binary)
    if host == "codex":
        options = [
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--json",
            "--disable",
            "hooks",
            "--disable",
            "shell_tool",
            "--disable",
            "multi_agent",
            "--disable",
            "multi_agent_v2",
            "--disable",
            "shell_snapshot",
            "--disable",
            "memories",
            "--disable",
            "apps",
            "-c",
            'web_search="disabled"',
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            'model_reasoning_effort="low"',
            "-m",
            "gpt-5.4-mini",
        ]
        created = verify(invoke([*base, *options, fresh_prompt], cwd, env), f"READY {nonce}")
        resumed = [*base, "resume", *options, str(created), resume_prompt]
    else:
        expected = uuid4()
        created = verify(
            invoke([*base, "--session-id", str(expected), fresh_prompt], cwd, env),
            f"READY {nonce}",
        )
        if created != expected:
            raise ProbeError("created-id-mismatch")
        resumed = [*base, "--resume", str(created), resume_prompt]
    if verify(invoke(resumed, cwd, env), f"RESUMED {nonce}") != created:
        raise ProbeError("resumed-id-mismatch")


def run(host: str, live: bool) -> dict[str, object]:
    binary = shutil.which(host)
    if not binary:
        raise ProbeError("provider-not-installed")
    with tempfile.TemporaryDirectory(prefix="macp-host-probe-", dir="/tmp") as path:
        root = Path(path).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        env = {
            "HOME": str(root),
            "CODEX_HOME": str(root / "codex"),
            "CLAUDE_CONFIG_DIR": str(root / "claude"),
            "PATH": os.defpath,
            "TMPDIR": str(root),
            "LANG": "C",
        }
        evidence = discover(host, str(Path(binary).resolve()), workspace, env)
        if not live:
            return {**evidence, "status": "discovery-only"}
        if host not in KEYS:
            raise ProbeError("live-isolation-unverified")
        if evidence != {"version": VERSIONS[host], "advertised_flags": True}:
            raise ProbeError("unreviewed-version-or-flags")
        key = os.environ.get(KEYS[host])
        if not key:
            raise ProbeError("scoped-api-credential-unavailable")
        env[KEYS[host]] = key
        round_trip(host, str(Path(binary).resolve()), workspace, env)
        return {**evidence, "status": "exact-cli-resume-verified", "idle_wake": "unverified"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=VERSIONS)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Authorize two billable prompts using a dedicated API key and unmanaged test host",
    )
    args = parser.parse_args()
    try:
        result = run(args.host, args.live)
    except ProbeError as exc:
        print(json.dumps({"host": args.host, "status": str(exc)}))
        return 1
    print(json.dumps({"host": args.host, **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
