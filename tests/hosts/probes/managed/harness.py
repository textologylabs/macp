"""Shared pieces for the managed-session probe runners.

Raw output (stdout, stderr, JSON-RPC transcripts) is written only under the output
directory the owner chooses, which should be private scratch space. Nothing here
prints tokens; redact() is applied to anything meant for a public record.
"""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROBE_SERVER = HERE / "probe_mcp.py"
UUID = re.compile(r"\b([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Variables an outer Claude Code session sets for its children. A managed session started
# by a desktop app would not inherit them, so the probe removes them.
SCRUB_PREFIXES = ("CLAUDE", "MCP_CONNECTION_NONBLOCKING")


def redact(text: str, home: str | None = None) -> str:
    """Shorten UUIDs to 8 characters, replace the home path with ~, drop e-mail addresses."""
    home = home if home is not None else str(Path.home())
    if home:
        text = text.replace(home, "~")
    text = UUID.sub(lambda m: m.group(1), text)
    return EMAIL.sub("<email>", text)


SECRET_KEYS = {
    "email",
    "workspacename",
    "userid",
    "accesstoken",
    "idtoken",
    "refreshtoken",
    "token",
    "orgname",
    "organization",
    "organizationname",
    "accountid",
    "apikey",
}


def scrub(value):
    """Copy of a JSON value with account and credential fields replaced by <redacted>."""
    if isinstance(value, dict):
        return {
            k: "<redacted>" if k.lower().replace("_", "") in SECRET_KEYS and v else scrub(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        return EMAIL.sub("<email>", value)
    return value


def clean_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(SCRUB_PREFIXES)}
    env.update(extra or {})
    return env


def make_workspace(root: Path) -> Path:
    """A throwaway git repository with one harmless file."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "README.txt").write_text("Disposable workspace for the MACP managed-session probe.\n")
    if not (root / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append({"_unparsed": line[:500]})
    return out


class Results:
    """One JSON file per tool, merged step by step so steps can be run separately."""

    def __init__(self, out_dir: Path, tool: str):
        self.dir = out_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = out_dir / f"{tool}-results.json"
        self.data = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"tool": tool, "steps": {}, "facts": {}}
        )

    def step(self, step_id: str, record: dict) -> dict:
        self.data["steps"][step_id] = record
        self.save()
        return record

    def fact(self, key: str, value) -> None:
        self.data["facts"][key] = value
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2, default=str))


def run_step(
    results: Results,
    step_id: str,
    argv: list,
    cwd: Path,
    env: dict,
    timeout: float,
    stdin: str | None = None,
) -> dict:
    """Run one command with a hard timeout; keep raw output in files beside the results."""
    out_file = results.dir / f"{step_id}.stdout"
    err_file = results.dir / f"{step_id}.stderr"
    started = time.time()
    timed_out = False
    with open(out_file, "wb") as out, open(err_file, "wb") as err:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=out,
            stderr=err,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            proc.communicate(input=stdin.encode() if stdin is not None else None, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_group(proc)
    record = {
        "argv": argv,
        "cwd": str(cwd),
        "started": started,
        "duration_s": round(time.time() - started, 2),
        "exit": proc.returncode,
        "timed_out": timed_out,
        "stdout": str(out_file),
        "stderr": str(err_file),
    }
    return results.step(step_id, record)


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, 15)
        proc.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired, PermissionError):
        try:
            os.killpg(proc.pid, 9)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()


class RpcClient:
    """Newline-delimited JSON-RPC over a child's stdio (Codex app-server, ACP).

    Every message in either direction is appended to a transcript file. Server-to-client
    requests are answered by `on_request(method, params) -> result`; notifications are
    kept in `self.notifications`.
    """

    def __init__(
        self,
        argv: list,
        cwd: Path,
        env: dict,
        transcript: Path,
        jsonrpc_field: bool = True,
        on_request=None,
    ):
        self.proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=open(str(transcript) + ".stderr", "wb"),
            start_new_session=True,
        )
        self.transcript = open(transcript, "a", encoding="utf-8")
        self.jsonrpc_field = jsonrpc_field
        self.on_request = on_request or (lambda method, params: None)
        self.inbox: queue.Queue = queue.Queue()
        self.notifications: list = []
        self.server_requests: list = []
        self.next_id = 0
        self.t0 = time.time()
        threading.Thread(target=self._reader, daemon=True).start()

    def _log(self, direction: str, message) -> None:
        self.transcript.write(
            json.dumps(
                {"t": round(time.time() - self.t0, 3), "dir": direction, "msg": scrub(message)}
            )
            + "\n"
        )
        self.transcript.flush()

    def _reader(self) -> None:
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self._log("in-unparsed", line[:2000])
                continue
            self._log("in", message)
            self.inbox.put(message)
        self.inbox.put(None)

    def _send(self, message: dict) -> None:
        if self.jsonrpc_field:
            message = {"jsonrpc": "2.0", **message}
        self._log("out", message)
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()

    def notify(self, method: str, params=None) -> None:
        message = {"method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def request(self, method: str, params=None, timeout: float = 60) -> dict:
        """Send a request and pump messages until its response. Returns the response."""
        self.next_id += 1
        ident = self.next_id
        message = {"id": ident, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        found = self.pump_until(lambda m: "method" not in m and m.get("id") == ident, timeout)
        return found if "_pump" not in found else {"id": ident, **found}

    def pump_until(self, predicate, timeout: float) -> dict:
        """Handle incoming messages until one satisfies predicate; answer server requests."""
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return {"_pump": "timeout", "timeout": True}
            try:
                incoming = self.inbox.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if incoming is None:
                return {"_pump": "closed", "closed": True, "exit": self.proc.poll()}
            if "method" in incoming and "id" in incoming:
                self.server_requests.append(incoming)
                result = self.on_request(incoming["method"], incoming.get("params") or {})
                if isinstance(result, dict) and "__error__" in result:
                    self._send({"id": incoming["id"], "error": result["__error__"]})
                else:
                    self._send({"id": incoming["id"], "result": result})
            elif "method" in incoming:
                self.notifications.append(incoming)
            if predicate(incoming):
                return incoming

    def close(self) -> int | None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            kill_group(self.proc)
        self.transcript.close()
        return self.proc.returncode


def probe_server_command() -> list:
    return [sys.executable, str(PROBE_SERVER)]


def macp_sessions() -> list:
    """Snapshot of `macp sessions --json` (addresses and titles only; no tokens are listed)."""
    try:
        out = subprocess.run(
            ["macp", "sessions", "--json"], capture_output=True, text=True, timeout=20
        ).stdout
        data = json.loads(out)
        return data if isinstance(data, list) else data.get("sessions", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
