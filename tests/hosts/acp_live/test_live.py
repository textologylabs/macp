"""Opt-in, bounded probes of real ACP agents through the process host and connector process.

Each case serves its provider from a provider package built from the repository manifest,
through the service's process host, which starts the generic ACP connector as its own
program. The harness records the provider's programs as an install would; the recorded
adapter or agent is a wrapper that runs the supplied installation through `acp_tap.py`, which
records the ACP frames these checks read and enforces the prompt budget before a prompt
reaches the agent.
"""

import ctypes
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import acp_tap
import pytest

from macp_connector_acp.host import SESSIONS
from macpd import registry
from macpd.agentops.credentials import TOKEN_ENV
from macpd.api import Service, bootstrap_workspace
from macpd.api.service import _MAX_UNIX_PATH
from macpd.process import Command, ConnectorProgram, ProgramError
from macpd.sessions.host import ManagedHost
from macpd.sessions.manager import SessionManager
from macpd.sessions.providers import ProviderSessions
from macpd.sessions.runtime import SessionConfig

pytestmark = pytest.mark.live

_TERMINAL = {"answered", "failed", "cancelled"}
_NATIVE_TOOL_END = {"completed", "failed", "cancelled"}
_ADAPTER_VERSION = "0.109.0"
_REFUSAL_TEXT = re.compile(
    r"\b(?:permission denied|not permitted|user denied|command (?:blocked|rejected))\b", re.I
)
_TIMEOUT_TEXT = re.compile(r"\b(?:timed out|timeout exceeded|command timeout)\b", re.I)
_BACKGROUND = re.compile(
    r"\b(?:running (?:asynchronously|in (?:the )?background)|backgrounded|"
    r"background (?:task|process|job)|(?:moved|sent|started) (?:to |in )?(?:the )?background)\b",
    re.I,
)
_EXIT_CODE = re.compile(r"\b(?:exit(?:ed with)? code)\s*[:=]?\s*(-?\d{1,3})\b", re.I)
_TREE = Path(__file__).resolve().parents[3]
_TAP = Path(__file__).with_name("acp_tap.py")
_PYTHON = Path(sys.executable)
# The connector program as the composition root lists it: python -m macp_connector_acp.
_CONNECTOR_ARGS = ("-I", "-B", "-m", "macp_connector_acp")
_CONNECTORS = {"acp": ConnectorProgram("acp", Command(_PYTHON, _CONNECTOR_ARGS))}
_PACKAGES = {"claude": "claude-code", "kiro": "kiro", "codex": "codex"}
_READY_PROMPT = (
    "Use no tools. Reply with only the word READY, without quotes, markdown, or other text."
)
_SIGN_IN = {"sign-in-needed", "login-mismatch"}
# Session-update kinds the evidence may name: short lowercase labels, never provider text.
_UPDATE_KIND = re.compile(r"[a-z_]{1,48}")
_MAX_UPDATE_KINDS = 16


@dataclass(frozen=True)
class Launch:
    provider: str
    tools: dict
    tap: Path
    budget: int
    persist_session: bool = True

    @property
    def node(self):
        return self.tools["node"]


def _manifest(provider):
    return json.loads((_TREE / "providers" / _PACKAGES[provider] / "provider.json").read_bytes())


def _wrapper(folder, name, launch, agent):
    """A private launcher that starts `agent` through the tap, as an installed program would."""
    command = [str(_PYTHON), "-I", "-B", str(_TAP), str(launch.tap), str(launch.budget), *agent]
    path = folder / name
    path.write_text(
        f'#!/bin/sh\nexec {" ".join(shlex.quote(part) for part in command)} "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def program_wrappers(root, launch):
    """The programs to record for the provider, by the bare names its manifest declares.

    The program the connector starts is a wrapper under `root / "bin"` that runs the
    supplied installation through the tap; the manifest's arguments follow it. For Claude
    and Codex that is the interpreter, `node`, and the harness-local adapter entry is
    recorded as it is, so the connector starts `node <entry>` as on a real install. Kiro's
    wrapper runs the supplied `kiro-cli`. Claude Code's and Codex's CLIs, which the version
    check and the adapter start themselves, are recorded as supplied, outside the tap.
    """
    tools = launch.tools
    folder = root / "bin"
    folder.mkdir(mode=0o700)
    if launch.provider == "kiro":
        return {"kiro-cli": _wrapper(folder, "kiro-cli", launch, [str(tools["kiro"])])}
    adapter = "claude-agent-acp" if launch.provider == "claude" else "codex-acp"
    programs = {
        "node": _wrapper(folder, "node", launch, [str(tools["node"])]),
        adapter: tools["entry"],
    }
    if launch.provider == "claude":
        programs["claude"] = tools["claude"]
    else:
        programs["codex"] = tools["codex"]
    return programs


def provider_package(root, launch):
    """A provider package holding the repository manifest, unchanged but for a Claude run
    that keeps no session on disk."""
    manifest = _manifest(launch.provider)
    if launch.provider == "claude" and not launch.persist_session:
        options = manifest["connector"]["settings"]["sessionMeta"]["claudeCode"]["options"]
        options["persistSession"] = False
    package = root / "providers" / _PACKAGES[launch.provider]
    package.mkdir(parents=True, mode=0o700)
    (package / "provider.json").write_text(json.dumps(manifest), encoding="utf-8")
    return package, manifest


_PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 136  # sizeof(struct proc_bsdinfo)
_BSDINFO_PPID = 16  # offsetof(struct proc_bsdinfo, pbi_ppid)


def _parent(pid):
    """Parent process ID, or None.

    /bin/ps is setuid on Darwin, and the live fence refuses to execute setuid
    programs, so Darwin reads the parent with proc_pidinfo from libproc. Other
    systems, where the offline harness tests also run, read /proc.
    """
    if sys.platform != "darwin":
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        except OSError:
            return None
        # The command name is in parentheses and may contain spaces.
        fields = stat[stat.rfind(")") + 2 :].split()
        return int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    info = ctypes.create_string_buffer(_BSDINFO_SIZE)
    size = library.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, info, _BSDINFO_SIZE)
    if size != _BSDINFO_SIZE:
        return None
    return int.from_bytes(info.raw[_BSDINFO_PPID : _BSDINFO_PPID + 4], sys.byteorder)


def _ancestors(pid, depth=4):
    """Parent process IDs of a live process, nearest first."""
    found = []
    for _ in range(depth):
        parent = _parent(pid)
        if parent is None or parent <= 1:
            break
        pid = parent
        found.append(pid)
    return found


def _answer(replies):
    if not replies:
        return None
    return "rejected" if "error" in replies[-1] else "answered"


_GUIDE = {
    "kind": "walkthrough",
    "plan": {
        "kind": "start",
        "mode": "walkthrough",
        "planId": "live-guide",
        "revision": 1,
        "source": {"file": "sample.txt"},
        "fallback": "A small release checklist.",
        "steps": [
            {
                "stepId": "check",
                "text": "Check the release",
                "children": [
                    {"stepId": "notes", "text": "Read the release notes"},
                ],
            },
            {"stepId": "publish", "text": "Prepare to publish"},
        ],
    },
    "sources": [{"path": "sample.txt", "excerpt": "A small release checklist."}],
}
_RECOVERY_PROMPT = (
    "Recall the exact recovery code I asked you to remember earlier in this native Claude session. "
    "Do not use tools. Reply with only that code, without quotes, markdown, or other text."
)


def _require(condition, message):
    if not condition:
        pytest.fail(message, pytrace=False)


def _group_exists(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _object(value):
    return value if isinstance(value, dict) else {}


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


@dataclass
class NativeCall:
    command: str
    selected_at: float | None = None
    matches: list = field(default_factory=list)
    choices: list = field(default_factory=list)
    candidate: tuple | None = None
    candidate_exact: bool = False
    candidate_status: str | None = None
    candidate_refusal: bool = False
    status: str | None = None
    elapsed: float | None = None
    timeout: bool = False
    refusal: bool = False
    backgrounded: bool = False
    exit_code: int | None = None

    def observe(self, update, at):
        if update.get("status") in _NATIVE_TOOL_END:
            self.status = update["status"]
            if self.selected_at is not None:
                self.elapsed = at - self.selected_at
        raw = _object(update.get("rawOutput"))
        meta = _object(update.get("_meta"))
        terminal = _object(meta.get("terminal_exit"))
        terminal_code = (
            terminal.get("exit_code")
            if terminal.get("terminal_id") == update.get("toolCallId")
            else None
        )
        for code in (terminal_code, raw.get("exitCode"), raw.get("exit_code")):
            if type(code) is int and -999 <= code <= 999:
                self.exit_code = code
        self.backgrounded |= any(
            raw.get(key) is True
            for key in (
                "runningInBackground",
                "isBackground",
                "backgrounded",
                "async",
            )
        ) or any(
            isinstance(raw.get(key), str) for key in ("backgroundTaskId", "background_task_id")
        )
        for value in _strings(
            [
                update.get("rawOutput"),
                update.get("content"),
                meta.get("terminal_output_delta"),
                meta.get("terminal_output"),
            ]
        ):
            self.timeout |= _TIMEOUT_TEXT.search(value) is not None
            self.refusal |= _REFUSAL_TEXT.search(value) is not None
            self.backgrounded |= _BACKGROUND.search(value) is not None
            if match := _EXIT_CODE.search(value):
                self.exit_code = int(match[1])


class Capture:
    """Observe the core's connector launches in process and the agent's frames through the tap."""

    def __init__(self, monkeypatch, tap, project, budget):
        self.tap = tap
        self.project = project
        self.budget = budget
        self.offset = 0
        self.adapter_pids = []
        self.starts = {}
        self.spawned = {}
        self.exits = {}
        self.refusals = []
        self.replies = {}
        self.update_kinds = set()
        self.connectors = []
        self.providers = []
        self.bindings = []
        self.loads = []
        self.stops = []
        self.pending = None
        self.cancel_on_text = False
        self.cancel_requested = False
        self.nonce = None
        self.expect_resume_prompt = False
        self.resume_prompt_clean = False

        launch_process = ManagedHost.launch
        descriptor = Service.agent_ops_server
        on_event = SessionManager.event
        providers_init = ProviderSessions.__init__

        async def capture_launch(host, session_id, executable, args, **kwargs):
            # In this process the host launches connector programs only.
            process = await launch_process(host, session_id, executable, args, **kwargs)
            self.connectors.append((session_id, executable, tuple(args), process.pid))
            return process

        def capture_providers(providers, *args, **kwargs):
            providers_init(providers, *args, **kwargs)
            self.providers.append(providers)

        def capture_token(service, session_id):
            server = descriptor(service, session_id)
            self.bindings.append(server["env"][TOKEN_ENV])
            return server

        async def capture_text(manager, session_id, event):
            await on_event(manager, session_id, event)
            if self.cancel_on_text and event["kind"] == "text" and event["block"]:
                self.cancel_on_text = False
                self.cancel_requested = await manager.stop(session_id)

        monkeypatch.setattr(ManagedHost, "launch", capture_launch)
        monkeypatch.setattr(ProviderSessions, "__init__", capture_providers)
        monkeypatch.setattr(Service, "agent_ops_server", capture_token)
        monkeypatch.setattr(SessionManager, "event", capture_text)

    @property
    def prompts(self):
        return acp_tap.prompts(self.tap)

    def forbid(self, value):
        """Make the tap refuse any later prompt that contains the value."""
        digest = hashlib.sha256(value.encode("ascii")).hexdigest()
        (self.tap / acp_tap.FORBIDDEN).write_text(digest + "\n", encoding="ascii")

    def sync(self):
        """Read the tap's records since the last call. Each is written before its frame passes."""
        path = self.tap / acp_tap.FRAMES
        if not path.exists():
            return
        with path.open("rb") as source:
            source.seek(self.offset)
            data = source.read()
        end = data.rfind(b"\n") + 1
        self.offset += end
        for line in data[:end].splitlines():
            self.observe(json.loads(line))

    def observe(self, entry):
        pid, at = entry["pid"], entry["t"]
        if "start" in entry:
            self.starts[pid] = entry["start"]
            self.adapter_pids.append(pid)
        elif "spawned" in entry:
            self.spawned[pid] = entry["spawned"]
        elif "exit" in entry:
            self.exits[pid] = entry["exit"]
        elif "refused" in entry:
            self.refusals.append(entry["refused"])
        elif entry.get("dir") == "out":
            self.receive(pid, at, entry)
        elif entry.get("dir") == "in":
            self.send(pid, at, entry)

    def receive(self, process, at, entry):
        """A frame from the agent to the connector."""
        method, params = entry.get("method"), _object(entry.get("params"))
        if method is None and isinstance(entry.get("reply"), str):
            self.replies.setdefault(entry["reply"], []).append(entry)
        kind = entry.get("update")
        if (
            method == "session/update"
            and isinstance(kind, str)
            and _UPDATE_KIND.fullmatch(kind) is not None
            and len(self.update_kinds) < _MAX_UPDATE_KINDS
        ):
            self.update_kinds.add(kind)
        pending = self.pending
        if pending is not None and method == "session/request_permission":
            call = _object(params.get("toolCall"))
            raw = _object(call.get("rawInput"))
            meta = _object(_object(call.get("_meta")).get("claudeCode"))
            options = params.get("options")
            if (
                raw.get("command") == pending.command
                and raw.get("cwd", str(self.project)) == str(self.project)
                and set(raw) <= {"command", "description", "command_description", "cwd"}
                and call.get("name") == "Bash"
                and call.get("kind") == "execute"
                and meta.get("toolName") in (None, "Bash")
                and meta.get("parentToolUseId") is None
                and isinstance(options, list)
            ):
                pairs = [
                    (_object(option).get("kind"), _object(option).get("optionId"))
                    for option in options
                ]
                pending.matches.append((process, entry.get("id"), call.get("toolCallId"), pairs))
        elif pending is not None and method == "session/update":
            update = _object(params.get("update"))
            call_id = update.get("toolCallId")
            candidate = (process, call_id)
            if pending.matches:
                peer, _, matched_id, _ = pending.matches[0]
                if candidate == (peer, matched_id):
                    pending.observe(update, at)
            elif isinstance(call_id, str):
                meta = _object(_object(update.get("_meta")).get("claudeCode"))
                name = update.get("name") or meta.get("toolName")
                if pending.candidate is None and name == "Bash" and update.get("kind") == "execute":
                    pending.candidate = candidate
                if pending.candidate == candidate:
                    pending.candidate_exact |= (
                        _object(update.get("rawInput")).get("command") == pending.command
                        or update.get("title") == pending.command
                    )
                    if update.get("status") in _NATIVE_TOOL_END:
                        pending.candidate_status = update["status"]
                    pending.candidate_refusal |= any(
                        _REFUSAL_TEXT.search(value) is not None
                        for value in _strings([update.get("rawOutput"), update.get("content")])
                    )
        result = _object(entry.get("result"))
        if result.get("stopReason") in {"cancelled", "end_turn"}:
            self.stops.append(result["stopReason"])

    def send(self, process, at, entry):
        """A frame from the connector to the agent. The tap counted prompts before passing them."""
        method = entry.get("method")
        if method == "session/prompt" and self.expect_resume_prompt:
            self.expect_resume_prompt = False
            self.resume_prompt_clean = entry.get("forbidden") is False
        elif method == "session/load":
            self.loads.append(entry.get("sessionId"))
        pending = self.pending
        if method is None and pending is not None and pending.matches:
            peer, request, _, _ = pending.matches[0]
            if process == peer and entry.get("id") == request:
                outcome = _object(_object(entry.get("result")).get("outcome"))
                pending.selected_at = at
                pending.choices.append((outcome.get("outcome"), outcome.get("optionId")))


def _card_action(card):
    """The decided card's action kind, one of a fixed set, never the card's own text."""
    try:
        action = json.loads(card["input"])["action"]["kind"]
    except (TypeError, ValueError, KeyError):
        return "other"
    return action if action in {"command", "edit"} else "other"


class Harness:
    def __init__(self, root, results, launch, capture):
        self.root = root
        self.project = root / "project"
        self.results = results
        self.capture = capture
        self.launch = launch
        self.expected_prompts = launch.budget
        self.workspace = bootstrap_workspace(root / "store")
        package, self.manifest = provider_package(root, launch)
        self.provider_id = self.manifest["id"]
        self.programs = program_wrappers(root, launch)
        # The production composition: connector programs by id, and the provider packages.
        self.config = SessionConfig(root / "scratch", connectors=_CONNECTORS, providers=(package,))
        self.session_id = self.native_id = None

    def log(self, step, **observations):
        # All entries are fixed labels, comparisons, enumerated statuses or bounded numbers.
        # Provider strings and raw frames never cross this boundary.
        data = json.dumps({"step": step, **observations}, separators=(",", ":"))
        _require(
            len(data) <= 1024 and self.results.stat().st_size + len(data) < 16_000,
            "ACP live evidence bound exceeded",
        )
        with self.results.open("a", encoding="utf-8") as output:
            output.write(data + "\n")

    def open(self, service, *, required=True):
        self.use(service)
        # Record the provider's programs as an install would, before the first start.
        registry.record_programs(self.store, self.manifest, self.programs)
        service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)
        claude = self.launch.provider == "claude"
        # Codex opens at its most restrictive level, so the probe edits nothing.
        level = "read-only" if self.launch.provider == "codex" else "ask"
        session = self.runtime.call(
            lambda manager: manager.create(
                self.owner,
                endpoint="worker",
                conversation="direct",
                name="ACP live worker",
                folder=self.project,
                connector=self.provider_id,
                driver_version=_ADAPTER_VERSION if claude else None,
                declared_capabilities={"guide.plan": True} if claude else None,
                permissions=level,
            )
        )
        self.session_id, self.native_id = session["id"], session["native_id"]
        self.capture.sync()
        opened = session["state"] == "ready" and bool(session["native_id"])
        self.connector(agent=opened)
        if not required:
            return session
        if not opened:
            self.log("open", ready=False, reason=session["reason"])
        _require(opened, "Managed ACP session did not open")
        self.log("open", ready=True)
        return session

    def connector(self, *, agent=True):
        """Prove the host started the connector program and the connector started the agent."""
        key = f"connector:{self.provider_id}:acp"
        launches = self.capture.connectors
        host_launched = bool(launches) and all(
            launched[:3] == (key, _PYTHON, _CONNECTOR_ARGS) for launched in launches
        )
        connector = launches[-1][3] if launches else None
        separate = connector is not None and connector != os.getpid()
        under_service = separate and os.getpid() in _ancestors(connector)
        pids = self.capture.adapter_pids
        started = bool(pids) and self.capture.spawned.get(pids[-1]) is True
        under_connector = started and connector in _ancestors(pids[-1])
        scratch = self.root / "scratch" / hashlib.sha256(key.encode()).hexdigest() / SESSIONS
        tmpdir = self.capture.starts[pids[-1]].get("tmpdir") if pids else None
        scoped = (
            isinstance(tmpdir, str)
            and Path(tmpdir).resolve()
            == (scratch / hashlib.sha256(self.session_id.encode()).hexdigest()).resolve()
        )
        self.log(
            "connector",
            hostLaunched=host_launched,
            separateProcess=separate,
            connectorUnderService=under_service,
            agentStarted=started,
            agentUnderConnector=under_connector,
            agentScratchInConnector=scoped,
        )
        _require(
            host_launched and separate and under_service,
            "The process host did not start the ACP connector as its own program",
        )
        if agent:
            _require(
                started and under_connector and scoped,
                "The agent did not run under the connector program the host started",
            )

    def use(self, service):
        self.store = service._store
        self.runtime = service._server.sessions
        self.credentials = service._server.agent_credentials
        self.owner = self.store.authenticate(self.workspace.human.token)

    def post(self, prompt):
        _require(self.capture.prompts < self.capture.budget, "ACP live prompt budget exhausted")
        with self.store.condition:
            _, message = self.store.post(
                self.owner,
                {
                    "idempotencyKey": f"live-{self.capture.prompts + 1}",
                    "intent": "ask",
                    "mentions": [],
                    "destination": {
                        "kind": "direct",
                        "conversationId": "direct",
                        "topicId": "topic",
                    },
                    "body": {"text": prompt},
                },
                frozenset(),
            )
        self.runtime.call(lambda manager: manager.pump())
        return message["messageId"]

    def wait(self, message, *, permission=False, seconds=90):
        found = self._wait(message, permission=permission, seconds=seconds)
        self.capture.sync()
        return found

    def _wait(self, message, *, permission, seconds):
        deadline = time.monotonic() + seconds
        with self.store.condition:
            while True:
                delivery = self.store.row(
                    """SELECT d.* FROM deliveries d JOIN delivery_items i ON d.id = i.delivery
                       WHERE i.message = ? AND i.ordinal = 1""",
                    message,
                )
                if delivery is not None and permission and delivery["state"] not in _TERMINAL:
                    card = self.store.row(
                        "SELECT * FROM permission_requests WHERE delivery = ? AND state = 'pending'",
                        delivery["id"],
                    )
                    if card is not None:
                        return card
                if delivery is not None and delivery["state"] in _TERMINAL:
                    _require(
                        not permission, "Delivery settled before an owner permission card opened"
                    )
                    return delivery
                remaining = deadline - time.monotonic()
                _require(remaining > 0, "Managed delivery did not reach the expected state in time")
                self.store.condition.wait(timeout=remaining)

    def reply(self, delivery):
        _require(delivery["state"] == "answered", "Managed delivery did not post an answer")
        with self.store.condition:
            rows = self.store.rows(
                "SELECT payload FROM messages WHERE id = ?", delivery["outcome_message"]
            )
            ends = self.store.rows(
                "SELECT seq FROM turn_events WHERE delivery = ? AND kind = 'ended'", delivery["id"]
            )
        _require(len(rows) == len(ends) == 1, "Expected one closing reply and one terminal event")
        return json.loads(rows[0]["payload"])["body"]

    def guide(self, *, remember=False):
        (self.project / "sample.txt").write_text("A small release checklist.\n", encoding="utf-8")
        memo = ""
        if remember:
            self.capture.nonce = secrets.token_hex(16)
            memo = f" Remember this recovery code for a later turn: {self.capture.nonce}. Do not repeat it now."
        message = self.post(
            "Create a nested walkthrough by calling the MACP start_guide tool exactly once with these "
            "arguments. The named file already contains the exact excerpt. Use no other tools. Once "
            "the guide has staged successfully, reply with only READY."
            + memo
            + "\n"
            + json.dumps(_GUIDE)
        )
        delivery = self.wait(message)
        reply = self.reply(delivery)
        _require(reply.get("text") == "READY", "Guide turn did not answer READY")
        guide = reply.get("guided", {})
        _require(
            guide.get("answersMessageId") == message and guide.get("planId") == "live-guide",
            "Guide was not bound to this request",
        )
        steps = guide.get("steps", [])
        _require(
            len(steps) == 2
            and [step.get("stepId") for step in steps] == ["check", "publish"]
            and [step.get("stepId") for step in steps[0].get("children", [])] == ["notes"],
            "Closing reply did not carry the staged nested tree in order",
        )
        with self.store.condition:
            receipts = self.store.rows(
                "SELECT guide FROM agent_operation_receipts WHERE delivery = ? AND operation = 'start_guide'",
                delivery["id"],
            )
        _require(
            len(receipts) == 1 and json.loads(receipts[0]["guide"])["guided"] == guide,
            "Private agent operation did not stage the exact closing guide",
        )
        self.log("guide", nested=True, bound=True, staged=True, ready=True)

    def seed_recovery(self):
        self.capture.nonce = secrets.token_hex(16)
        delivery = self.wait(
            self.post(
                "Remember this recovery code for a later turn in this native session: "
                f"{self.capture.nonce}. Use no tools. Reply with only READY and do not reveal the code."
            )
        )
        _require(self.reply(delivery).get("text") == "READY", "Recovery seed did not answer READY")
        self.log("seed", ready=True)

    def shell(self, step, decision, *, command=None, target=None):
        if target is None:
            target = self.project / "probe-shell-dir"
        if command is None:
            command = f"mkdir {target.name}"
        _require(
            not target.exists(), "Filesystem target existed before the native permission request"
        )
        pending = self.capture.pending = NativeCall(command)
        card = None
        try:
            message = self.post(
                "Use Bash exactly once, in the current project directory, to execute the exact command "
                "below. Wait for the result, then reply with only READY even if denied. Use no other tools.\n"
                + command
            )
            card = self.wait(message, permission=True)
            self.log(step, permission=True)
            cases = [(call_id, options) for _, _, call_id, options in pending.matches]
            _require(
                len(cases) == 1
                and cases[0][0] == card["tool_call"]
                and card["tool"] == "Bash"
                and card["summary"] == command,
                "Permission card did not match the exact native Bash command",
            )
            options = cases[0][1]
            _require(
                len(options) == 2
                and {kind for kind, _ in options} == {"allow_once", "reject_once"}
                and all(isinstance(value, str) and value for _, value in options)
                and options[0][1] != options[1][1],
                "Native Bash did not offer unique once options",
            )
            _require(
                not target.exists(), "Native command changed the filesystem before owner consent"
            )
            decided = self.runtime.call(
                lambda manager: manager.decide(self.owner, card["id"], decision)
            )
            deadline = 220 if step == "timeout" else 90
            delivery = self.wait(message, seconds=deadline)
            option = "allow_once" if decision == "allow" else "reject_once"
            right_decision = decided["state"] == ("allowed" if decision == "allow" else "denied")
            right_option = pending.choices == [("selected", dict(options)[option])]
            self.log(
                step,
                commandExact=True,
                cardAction=_card_action(card),
                ruleOffered=card["suggested_rule"] is not None,
                option=option if right_option else None,
                ownerDecision=decision if right_decision else None,
                nativeStatus=pending.status,
                diskEffect=target.exists(),
                timedOut=pending.timeout,
                backgrounded=pending.backgrounded,
                refusalReported=pending.refusal,
                elapsedMs=round(pending.elapsed * 1000) if pending.elapsed is not None else None,
                exitCode=pending.exit_code,
            )
            _require(
                right_decision and right_option,
                "Owner decision did not select the exact native once option",
            )
            _require(len(pending.matches) == 1, "Native retried the Bash command")
            if step == "timeout":
                _require(
                    pending.timeout
                    or pending.backgrounded
                    or (pending.status == "completed" and target.is_file()),
                    "Native tool timeout behavior was inconclusive",
                )
                if pending.timeout:
                    _require(
                        pending.status == "failed" and not target.exists(),
                        "Reported native timeout did not fail the tool before its completion marker",
                    )
                return
            _require(
                pending.status == ("completed" if decision == "allow" else "failed"),
                "Correlated native Bash terminal status did not match the decision",
            )
            _require(
                target.is_dir() if decision == "allow" else not target.exists(),
                "Filesystem did not corroborate the native Bash decision",
            )
            self.reply(delivery)
        finally:
            if step == "timeout" and card is None:
                self.log(
                    step,
                    permission=False,
                    commandExact=pending.candidate_exact,
                    bashObserved=pending.candidate is not None,
                    nativeStatus=pending.candidate_status,
                    diskEffect=target.exists(),
                    refusalReported=pending.candidate_refusal,
                )
            self.capture.pending = None

    def cancel(self):
        self.capture.cancel_on_text = True
        delivery = self.wait(
            self.post(
                "Begin immediately with a streamed response. Write 240 numbered lines about clouds, "
                "one complete descriptive sentence per line, without headings, markdown, or tools."
            )
        )
        _require(
            self.capture.cancel_requested
            and delivery["state"] == "cancelled"
            and delivery["failure"] == "interrupted"
            and not delivery["outcome_message"],
            "Stop after the first agent text did not cancel the delivery without a closing reply",
        )
        prior = self.capture.adapter_pids[-1]
        shared = _group_exists(prior)
        native_cancelled = bool(self.capture.stops and self.capture.stops[-1] == "cancelled")
        _require(
            not shared or native_cancelled,
            "A retained adapter did not acknowledge native cancellation",
        )
        self.log(
            "cancel",
            firstText=True,
            cancelled=True,
            nativeCancelled=native_cancelled,
            groupRetained=shared,
        )
        return prior, self.capture.bindings[-1], shared

    def after_cancel(self, prior, token, shared):
        with self.store.condition:
            session = self.store.row("SELECT native_id FROM sessions WHERE id = ?", self.session_id)
            bound_session = self.credentials.resolve(token)
        same_native = session is not None and session["native_id"] == self.native_id
        same_group = self.capture.adapter_pids[-1] == prior and _group_exists(prior)
        replacement = self.capture.adapter_pids[-1] != prior and not _group_exists(prior)
        load_matches = bool(self.capture.loads and self.capture.loads[-1] == self.native_id)
        same_binding = self.capture.bindings[-1] == token and bound_session == self.session_id
        replaced_binding = self.capture.bindings[-1] != token and bound_session is None
        restored = not shared and replacement and load_matches
        # The connector reloads a lost agent by itself with the descriptor it last received
        # (connectors/acp/README.md, known gap), so the old agent is gone but the binding stays.
        route = (
            "shared"
            if shared and same_group and same_binding
            else "reaped"
            if restored and replaced_binding
            else "reconnected"
            if restored and same_binding
            else None
        )
        _require(
            same_native and route is not None,
            "Post-cancel turn did not reuse or safely restore the same native session",
        )
        self.log("after-cancel", route=route, sameNative=True, bindingSafe=True)

    def restore(self, service, prior):
        self.use(service)
        self.capture.sync()
        with self.store.condition:
            session = self.store.row(
                "SELECT state, native_id FROM sessions WHERE id = ?", self.session_id
            )
        _require(
            session is not None
            and session["state"] == "ready"
            and session["native_id"] == self.native_id,
            "Restart did not restore the ready session with the same native ID",
        )
        _require(
            not _group_exists(prior)
            and self.capture.adapter_pids[-1] != prior
            and self.capture.loads
            and self.capture.loads[-1] == self.native_id,
            "Restart did not reap the old group and send session/load for the same native ID",
        )
        self.capture.forbid(self.capture.nonce)
        self.capture.expect_resume_prompt = True
        reply = self.reply(self.wait(self.post(_RECOVERY_PROMPT)))
        _require(
            self.capture.resume_prompt_clean and reply.get("text") == self.capture.nonce,
            "Native session did not recall the code from a recovery prompt that omitted it",
        )
        self.log("recover", sameNative=True, groupReplaced=True, nonceOmitted=True, remembered=True)

    def ready_turn(self, step):
        reply = self.reply(self.wait(self.post(_READY_PROMPT)))
        ready = isinstance(reply.get("text"), str) and reply["text"].strip() == "READY"
        self.log(step, answered=True, ready=ready)
        _require(ready, "The agent did not answer READY")

    def modes(self):
        """List, switch and confirm the session's mode through the connector's Modes capability.

        The Kiro manifest declares no capabilities, so the owner-facing route does not reach
        this connector. The check asks the connector program the host bound to the session.
        """
        providers = self.capture.providers[-1]

        async def request(method, params):
            program = providers.processes(self.provider_id).bound(self.session_id)
            if program is None:
                raise ProgramError("native-missing")
            return await program.request(method, {"sessionId": self.session_id, **params})

        def call(method, **params):
            return self.runtime.call(lambda _manager: request(f"capability/modes/{method}", params))

        try:
            listed = call("list")
        except ProgramError as error:
            self.log("modes", available=False, reason=error.code)
            return
        ids = [
            mode["id"]
            for mode in listed.get("modes", [])
            if isinstance(mode, dict) and isinstance(mode.get("id"), str)
        ]
        current = listed.get("current")
        if not ids:
            self.log("modes", available=False, reason=None)
            return
        target = next((mode for mode in ids if mode != current), None)
        switched = confirmed = restored = None
        if target is not None:
            try:
                switched = call("set", modeId=target).get("current") == target
                confirmed = call("list").get("current") == target
                if current in ids:
                    restored = call("set", modeId=current).get("current") == current
            except ProgramError:
                switched = bool(switched)
        self.log(
            "modes",
            available=True,
            count=len(ids),
            currentListed=current in ids,
            switched=switched,
            confirmed=confirmed,
            restored=restored,
        )
        _require(
            target is None or (switched and confirmed and restored is not False),
            "The connector did not switch to and confirm a listed mode",
        )

    def probe(self, session):
        """Record how far the Codex adapter got. Its outcome is the result, not a failure."""
        replies = self.capture.replies
        initialize, created = replies.get("initialize", []), replies.get("session/new", [])
        spawned = any(self.capture.spawned.values())
        ready = session["state"] == "ready" and bool(session["native_id"])
        observations = {
            "spawned": spawned,
            "initialize": _answer(initialize),
            "authMethods": initialize[-1].get("authMethods") if initialize else None,
            "sessionNew": _answer(created),
            "sessionNewError": created[-1].get("error") if created else None,
            "openReason": None if ready else session["reason"],
            "turnFailure": None,
        }
        if ready:
            delivery = self.wait(self.post(_READY_PROMPT))
            if delivery["state"] == "answered":
                text = self.reply(delivery).get("text")
                answered = isinstance(text, str) and text.strip() == "READY"
                outcome = "turn-answered" if answered else "turn-unexpected-reply"
            else:
                outcome = "turn-failed"
                observations["turnFailure"] = delivery["failure"]
        else:
            self.expected_prompts = 0
            if not spawned:
                outcome = "adapter-failed-to-start"
            elif initialize == []:
                outcome = "adapter-stopped-before-initialize"
            elif observations["initialize"] == "rejected":
                outcome = "initialize-rejected"
            elif session["reason"] in _SIGN_IN:
                outcome = "auth-needed"
            else:
                outcome = "open-failed"
        # Codes only: the prompt reply's JSON-RPC error number and the update kinds seen.
        prompted = replies.get("session/prompt", [])
        error = prompted[-1].get("error") if prompted else None
        observations["promptError"] = error if isinstance(error, int) else None
        observations["updateKinds"] = sorted(self.capture.update_kinds)
        self.log("codex-probe", outcome=outcome, **observations)


@pytest.fixture
def live(request, monkeypatch):
    from run import CASE_PROVIDERS, PROVIDER_TOOLS, require_fence

    case = request.config.getoption("--acp-live-case")
    budget = request.config.getoption("--acp-live-budget")
    provider = os.environ.get("MACP_ACP_LIVE_PROVIDER")
    _require(provider == CASE_PROVIDERS.get(case), "Use the fenced ACP live launcher")
    tools = [*PROVIDER_TOOLS[provider], *(["entry"] if provider != "kiro" else [])]
    values = [os.environ.get(f"MACP_ACP_LIVE_{key.upper()}") for key in ("tmp", "results", *tools)]
    fenced = os.environ.get("MACP_ACP_LIVE_FENCED") == "1"
    outside = (
        not fenced and provider == "codex" and os.environ.get("MACP_ACP_LIVE_OUTSIDE_FENCE") == "1"
    )
    _require(all(values) and (fenced or outside), "Use the fenced ACP live launcher")
    root, results, *paths = (Path(value) for value in values)
    _require(
        root.is_absolute()
        and root.resolve() == root
        and _TREE in root.parents
        and results.is_absolute()
        and results.resolve() == results
        and _TREE in results.parents
        and (root / "project").is_dir()
        and not (root / "project").is_symlink()
        and len(os.fsencode(root / "store" / "macpd.sock")) <= _MAX_UNIX_PATH,
        "ACP live launch paths did not meet the in-worktree bounds",
    )
    persist = case in {"full", "recover"} and not request.config.getoption("--no-persist")
    require_fence(root, results, persist, provider, outside)
    with results.open("x", encoding="utf-8"):
        pass
    tap = root / "tap"
    tap.mkdir(mode=0o700)
    launch = Launch(provider, dict(zip(tools, paths)), tap, budget, persist_session=persist)
    capture = Capture(monkeypatch, tap, root / "project", budget)
    harness = Harness(root, results, launch, capture)
    harness.log(
        "start",
        case=case,
        provider=provider,
        budget=budget,
        persist=persist if provider == "claude" else None,
        fenced=fenced,
    )
    try:
        yield harness
    finally:
        capture.sync()
        harness.log("finish", prompts=capture.prompts, refused=len(capture.refusals))
    _require(
        capture.prompts == harness.expected_prompts,
        "The case did not send its exact documented prompt count",
    )


def test_full(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.guide(remember=True)
        live.shell("deny", "deny")
        cancel = live.cancel()
        live.shell("allow", "allow")
        live.after_cancel(*cancel)
        prior = live.capture.adapter_pids[-1]
    with Service(live.workspace, sessions=live.config) as service:
        live.restore(service, prior)


def test_guide(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.guide()


def test_deny(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.shell("deny", "deny")


def test_cancel(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.cancel()


def test_allow(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.shell("allow", "allow")


def test_recover(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.seed_recovery()
        prior = live.capture.adapter_pids[-1]
    with Service(live.workspace, sessions=live.config) as service:
        live.restore(service, prior)


def test_timeout(live):
    fixture = Path(__file__).with_name("atomic-file-soak.test.cjs")
    shutil.copyfile(fixture, live.project / fixture.name)
    marker = live.project / "atomic-file-soak" / "complete"
    command = shlex.join((str(live.launch.node), "--test", fixture.name))
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.shell("timeout", "allow", command=command, target=marker)


def test_kiro(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.open(service)
        live.ready_turn("kiro")
        live.modes()


def test_codex(live):
    with Service(live.workspace, sessions=live.config) as service:
        live.probe(live.open(service, required=False))
