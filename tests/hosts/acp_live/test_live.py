"""Opt-in, bounded probes of the real Claude ACP v1 managed-session path."""

import importlib.util
import json
import os
import re
import secrets
import shlex
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from macp_connector_acp._acp_rpc import Rpc
from macp_connector_acp.driver import AcpDriver
from macp_connector_acp.settings import parse_settings
from macpd.agentops.credentials import TOKEN_ENV
from macpd.api import Service, bootstrap_workspace
from macpd.api.service import _MAX_UNIX_PATH
from macpd.sessions.host import ManagedHost, _ManagedProcess
from macpd.sessions.manager import SessionManager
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
# tests/connectors/acp is not on this module's import path.
_SETTINGS = importlib.util.spec_from_file_location(
    "acp_live_claude_settings",
    Path(__file__).resolve().parents[2] / "connectors" / "acp" / "claude_settings.py",
)
assert _SETTINGS is not None and _SETTINGS.loader is not None
claude_settings = importlib.util.module_from_spec(_SETTINGS)
_SETTINGS.loader.exec_module(claude_settings)


@dataclass(frozen=True)
class Launch:
    node: Path
    entry: Path
    claude: Path
    persist_session: bool = True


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

    def observe(self, update):
        if update.get("status") in _NATIVE_TOOL_END:
            self.status = update["status"]
            if self.selected_at is not None:
                self.elapsed = time.monotonic() - self.selected_at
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
    def __init__(self, monkeypatch, launch, project, budget):
        self.budget = budget
        self.prompts = 0
        self.adapter_pids = []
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
        dispatch = Rpc._dispatch
        write = _ManagedProcess.write
        on_event = SessionManager.event

        async def capture_launch(host, session_id, executable, args, **kwargs):
            process = await launch_process(host, session_id, executable, args, **kwargs)
            if executable == launch.node and tuple(args) == (str(launch.entry),):
                self.adapter_pids.append(process.pid)
            return process

        def capture_token(service, session_id):
            server = descriptor(service, session_id)
            self.bindings.append(server["env"][TOKEN_ENV])
            return server

        async def receive(rpc, frame):
            method, params = frame.get("method"), _object(frame.get("params"))
            pending = self.pending
            if pending is not None and method == "session/request_permission":
                call = _object(params.get("toolCall"))
                raw = _object(call.get("rawInput"))
                meta = _object(_object(call.get("_meta")).get("claudeCode"))
                options = params.get("options")
                if (
                    raw.get("command") == pending.command
                    and raw.get("cwd", str(project)) == str(project)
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
                    pending.matches.append(
                        (rpc.process, frame.get("id"), call.get("toolCallId"), pairs)
                    )
            elif pending is not None and method == "session/update":
                update = _object(params.get("update"))
                call_id = update.get("toolCallId")
                candidate = (rpc.process, call_id)
                if pending.matches:
                    process, _, matched_id, _ = pending.matches[0]
                    if candidate == (process, matched_id):
                        pending.observe(update)
                elif isinstance(call_id, str):
                    meta = _object(_object(update.get("_meta")).get("claudeCode"))
                    name = update.get("name") or meta.get("toolName")
                    if (
                        pending.candidate is None
                        and name == "Bash"
                        and update.get("kind") == "execute"
                    ):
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
                            for value in _strings(
                                [
                                    update.get("rawOutput"),
                                    update.get("content"),
                                ]
                            )
                        )
            result = frame.get("result")
            if isinstance(result, dict) and result.get("stopReason") in {"cancelled", "end_turn"}:
                self.stops.append(result["stopReason"])
            await dispatch(rpc, frame)

        async def send(process, data):
            frame = json.loads(data)
            method, params = frame.get("method"), _object(frame.get("params"))
            if method == "session/prompt":
                if self.prompts >= self.budget:
                    raise RuntimeError("ACP live prompt budget exhausted")
                if self.expect_resume_prompt:
                    self.resume_prompt_clean = all(self.nonce not in s for s in _strings(params))
                    if not self.resume_prompt_clean:
                        raise RuntimeError("Recovery prompt contained the recovery code")
                self.prompts += 1
            elif method == "session/load":
                self.loads.append(params.get("sessionId"))
            pending = self.pending
            selection = None
            if pending is not None and pending.matches:
                peer, request, _, _ = pending.matches[0]
                if process is peer and frame.get("id") == request and method is None:
                    result = _object(_object(frame.get("result")).get("outcome"))
                    selection = (result.get("outcome"), result.get("optionId"))
                    pending.selected_at = time.monotonic()
            await write(process, data)
            if selection is not None:
                pending.choices.append(selection)

        async def capture_text(manager, session_id, event):
            await on_event(manager, session_id, event)
            if self.cancel_on_text and event["kind"] == "text" and event["block"]:
                self.cancel_on_text = False
                self.cancel_requested = await manager.stop(session_id)

        monkeypatch.setattr(ManagedHost, "launch", capture_launch)
        monkeypatch.setattr(Service, "agent_ops_server", capture_token)
        monkeypatch.setattr(Rpc, "_dispatch", receive)
        monkeypatch.setattr(_ManagedProcess, "write", send)
        monkeypatch.setattr(SessionManager, "event", capture_text)


class Harness:
    def __init__(self, root, results, launch, capture):
        self.project = root / "project"
        self.results = results
        self.capture = capture
        self.launch = launch
        self.workspace = bootstrap_workspace(root / "store")
        settings = parse_settings(
            claude_settings.claude_settings(
                launch.node, launch.entry, launch.claude, persist_session=launch.persist_session
            )
        )
        self.config = SessionConfig(root / "scratch", driver=lambda host: AcpDriver(host, settings))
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

    def open(self, service):
        self.use(service)
        service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)
        session = self.runtime.call(
            lambda manager: manager.create(
                self.owner,
                endpoint="worker",
                conversation="direct",
                name="ACP live worker",
                folder=self.project,
                connector="macp.claude-code",
                driver_version=_ADAPTER_VERSION,
                declared_capabilities={"guide.plan": True},
            )
        )
        _require(
            session["state"] == "ready" and session["native_id"], "Managed ACP session did not open"
        )
        self.session_id, self.native_id = session["id"], session["native_id"]
        self.log("open", ready=True)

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
        _require(
            same_native
            and (
                (shared and same_group and same_binding)
                or (not shared and replacement and load_matches and replaced_binding)
            ),
            "Post-cancel turn did not reuse or safely restore the same native session",
        )
        self.log(
            "after-cancel",
            route="shared" if shared else "reaped",
            sameNative=True,
            bindingSafe=True,
        )

    def restore(self, service, prior):
        self.use(service)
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
        self.capture.expect_resume_prompt = True
        reply = self.reply(self.wait(self.post(_RECOVERY_PROMPT)))
        _require(
            self.capture.resume_prompt_clean and reply.get("text") == self.capture.nonce,
            "Native session did not recall the code from a recovery prompt that omitted it",
        )
        self.log("recover", sameNative=True, groupReplaced=True, nonceOmitted=True, remembered=True)


@pytest.fixture
def live(request, monkeypatch):
    from run import require_fence

    values = [
        os.environ.get(f"MACP_ACP_LIVE_{key}")
        for key in ("TMP", "RESULTS", "NODE", "ENTRY", "CLAUDE")
    ]
    _require(
        all(values) and os.environ.get("MACP_ACP_LIVE_FENCED") == "1",
        "Use the fenced ACP live launcher",
    )
    root, results, node, entry, claude = (Path(value) for value in values)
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
    case = request.config.getoption("--acp-live-case")
    budget = request.config.getoption("--acp-live-budget")
    persist = case in {"full", "recover"} and not request.config.getoption("--no-persist")
    require_fence(root, results, persist)
    with results.open("x", encoding="utf-8"):
        pass
    launch = Launch(node, entry, claude, persist_session=persist)
    capture = Capture(monkeypatch, launch, root / "project", budget)
    harness = Harness(root, results, launch, capture)
    harness.log("start", case=case, budget=budget, persist=persist)
    try:
        yield harness
    finally:
        harness.log("finish", prompts=capture.prompts)
    _require(capture.prompts == budget, "The case did not send its exact documented prompt count")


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
