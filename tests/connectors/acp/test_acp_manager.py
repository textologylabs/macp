"""Run managed deliveries against a scripted ACP subprocess."""

# Most tests here drive AcpDriver in-process, because they prove credential rotation
# that the process protocol cannot yet carry: it sends agentOps only on session/open
# and session/recover. test_bound_acp_connector_files_one_closing_reply_per_turn runs
# the same managed flow through the connector process.

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest
from acp_fake import NATIVE_ID, configure, wire
from claude_settings import claude_settings
from process_harness import connector_driver

from macp_connector_acp.driver import AcpDriver
from macp_connector_acp.settings import parse_settings
from macpd.agentops import private
from macpd.agentops.credentials import TOKEN_ENV
from macpd.api import Service, bootstrap_workspace
from macpd.ledger import views
from macpd.sessions.manager import SessionManager
from macpd.sessions.runtime import SessionConfig
from macpd.store.wire import WireError


@pytest.fixture
def managed(request):
    cache = Path.cwd() / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="acp-", dir=cache) as temporary:
        root = Path(temporary)
        project = root / "project"
        project.mkdir()
        fake_cli = root / "test-version"
        fake_cli.write_text(f"#!{sys.executable}\nprint('2.1.400 (Claude Code)')\n")
        fake_cli.chmod(0o700)
        settings = parse_settings(
            claude_settings(
                node=Path(sys.executable),
                entry=Path(__file__).with_name(getattr(request, "param", "acp_fake.py")).resolve(),
                claude=fake_cli,
            )
        )
        config = SessionConfig(root / "scratch", driver=lambda host: AcpDriver(host, settings))
        yield project, bootstrap_workspace(root / "ws"), config


@pytest.fixture
def connected():
    cache = Path.cwd() / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="acp-", dir=cache) as temporary:
        root = Path(temporary)
        project = root / "project"
        project.mkdir()
        fake_cli = root / "test-version"
        fake_cli.write_text(f"#!{sys.executable}\nprint('2.1.400 (Claude Code)')\n")
        fake_cli.chmod(0o700)
        settings = claude_settings(
            node=Path(sys.executable),
            entry=Path(__file__).with_name("acp_fake.py").resolve(),
            claude=fake_cli,
        )
        driver = connector_driver(settings, root / "connector")
        config = SessionConfig(root / "scratch", driver=driver)
        try:
            yield project, bootstrap_workspace(root / "ws"), config
        finally:
            # A test that fails before its in-loop shutdown leaves no connector behind.
            driver.kill()


def _open(service, workspace, project, *, guide_enabled=True):
    service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)
    owner = service._store.authenticate(workspace.human.token)
    runtime = service._server.sessions
    session = runtime.call(
        lambda manager: manager.create(
            owner,
            endpoint="worker",
            conversation="direct",
            name="Test worker",
            folder=project,
            connector="macp.claude-code",
            driver_version="0.109.0-fixture",
            declared_capabilities={"guide.plan": guide_enabled},
        )
    )
    assert (session["state"], session["native_id"]) == ("ready", NATIVE_ID), session["reason"]
    return runtime, owner, session


def _post(store, runtime, owner, index):
    with store.condition:
        _, message = store.post(
            owner,
            {
                "idempotencyKey": f"ask-{index}",
                "intent": "ask",
                "mentions": [],
                "destination": {"kind": "direct", "conversationId": "direct", "topicId": "topic"},
                "body": {"text": "Review the sample."},
            },
            frozenset(),
        )
    runtime.call(lambda manager: manager.pump())
    return message["messageId"]


def _wait(store, message, *, terminal):
    deadline = time.monotonic() + 10
    with store.condition:
        while True:
            delivery = store.row(
                """SELECT d.* FROM deliveries d JOIN delivery_items i ON d.id = i.delivery
                   WHERE i.message = ? AND i.ordinal = 1""",
                message,
            )
            if delivery:
                if delivery["state"] in {"answered", "failed", "cancelled"}:
                    assert terminal, delivery["failure"]
                    return delivery
                if not terminal:
                    card = store.row(
                        "SELECT id FROM permission_requests WHERE delivery = ? AND state = 'pending'",
                        delivery["id"],
                    )
                    if card:
                        return delivery, card["id"]
            remaining = deadline - time.monotonic()
            assert remaining > 0, "The scripted ACP delivery did not reach the expected state"
            store.condition.wait(timeout=remaining)


def _closing_reply(store, delivery):
    with store.condition:
        assert delivery["state"] == "answered", delivery["failure"]
        reply = store.row("SELECT payload FROM messages WHERE id = ?", delivery["outcome_message"])
        body = json.loads(reply["payload"])["body"]
        assert body["text"] == "AFTER"
        ended = store.rows(
            "SELECT seq FROM turn_events WHERE delivery = ? AND kind = 'ended'",
            delivery["id"],
        )
        assert len(ended) == 1
        return body


def _prompts(project):
    return [row for row in wire(project) if row.get("input", {}).get("method") == "session/prompt"]


def test_bound_acp_driver_files_one_closing_reply_per_turn(managed):
    project, workspace, config = managed
    configure(project, scenario="stream", replay=True)
    with Service(workspace, sessions=config) as service:
        store = service._store
        runtime, owner, _ = _open(service, workspace, project)
        for index in range(2):
            message = _post(store, runtime, owner, index)
            _closing_reply(store, _wait(store, message, terminal=True))
        with store.condition:
            assert store.row("SELECT COUNT(*) AS n FROM messages")["n"] == 4
        assert len(_prompts(project)) == 2


def test_bound_acp_connector_files_one_closing_reply_per_turn(connected):
    project, workspace, config = connected
    configure(project, scenario="stream", replay=True)
    with Service(workspace, sessions=config) as service:
        store = service._store
        runtime, owner, _ = _open(service, workspace, project)
        for index in range(2):
            message = _post(store, runtime, owner, index)
            _closing_reply(store, _wait(store, message, terminal=True))
        with store.condition:
            assert store.row("SELECT COUNT(*) AS n FROM messages")["n"] == 4
        assert len(_prompts(project)) == 2
        # The connector processes belong to the service's event loop.
        runtime.call(lambda _manager: config.driver.shutdown())


def _guide_packet(project, index):
    filename, excerpt = f"sample-{index}.txt", f"Example output for request {index}."
    (project / filename).write_text(excerpt, encoding="utf-8")
    return json.dumps(
        {
            "op": "start_guide",
            "input": {
                "kind": "walkthrough",
                "plan": {
                    "kind": "start",
                    "mode": "walkthrough",
                    "planId": f"plan-{index}",
                    "revision": 1,
                    "source": {"file": filename},
                    "fallback": excerpt,
                    "steps": [{"stepId": "first", "text": excerpt}],
                },
                "sources": [{"path": filename, "excerpt": excerpt}],
            },
        }
    ).encode()


@pytest.fixture
def bindings(monkeypatch):
    descriptor = Service.agent_ops_server
    bindings = []

    def capture_binding(service, session_id):
        server = descriptor(service, session_id)
        # Keep the credential in memory. The scripted peer redacts every native env value.
        bindings.append(server["env"][TOKEN_ENV])
        return server

    monkeypatch.setattr(Service, "agent_ops_server", capture_binding)
    return bindings


def test_reused_acp_process_binds_each_guide_to_its_live_delivery(managed, bindings):
    project, workspace, config = managed
    configure(project, scenario="permit")
    with Service(workspace, sessions=config) as service:
        store = service._store
        credentials = service._server.agent_credentials
        runtime, owner, session = _open(service, workspace, project)
        (token,) = bindings
        expected = []
        first_pending = None
        for index in range(2):
            message = _post(store, runtime, owner, index)
            delivery, card = _wait(store, message, terminal=False)
            packet = _guide_packet(project, index)
            with store.condition:
                pending = private.begin(store, credentials, token)
                assert (pending.session, pending.delivery) == (session["id"], delivery["id"])
                if first_pending is not None:
                    with pytest.raises(WireError) as stale:
                        private.finish(store, credentials, token, first_pending, packet)
                    assert stale.value.code == "request_closed"
                else:
                    first_pending = pending
                assert private.finish(store, credentials, token, pending, packet) == {
                    "message_id": None
                }
                expected.append((delivery["id"], message, f"plan-{index}"))
            runtime.call(lambda manager: manager.decide(owner, card, "allow"))
            settled = _wait(store, message, terminal=True)
            guide = _closing_reply(store, settled)["guided"]
            assert (guide["answersMessageId"], guide["planId"]) == (message, f"plan-{index}")
            with store.condition, pytest.raises(WireError) as inactive:
                private.begin(store, credentials, token)
            assert inactive.value.code == "request_closed"

        message = _post(store, runtime, owner, 2)
        _wait(store, message, terminal=False)
        with store.condition:
            stopping = private.begin(store, credentials, token)
        assert runtime.call(lambda manager: manager.stop(session["id"]))
        with store.condition, pytest.raises(WireError) as stopped:
            private.finish(store, credentials, token, stopping, _guide_packet(project, 2))
        assert stopped.value.code == "request_closed"
        assert _wait(store, message, terminal=True)["state"] == "cancelled"

        with store.condition:
            staged = [
                (row["delivery"], guide["answersMessageId"], guide["planId"])
                for row in store.rows(
                    "SELECT delivery, guide FROM agent_operation_receipts WHERE operation = 'start_guide'",
                )
                for guide in [json.loads(row["guide"])["guided"]]
            ]
        assert sorted(staged) == sorted(expected)
        prompt_pids = [row["pid"] for row in _prompts(project)]
        assert len(prompt_pids) == 3
        assert len(set(prompt_pids)) == 1
        issued = len(bindings)
        assert issued == 1
        runtime.call(lambda manager: manager.shutdown())
        with pytest.raises(ProcessLookupError):
            os.kill(prompt_pids[0], 0)
        with store.condition, pytest.raises(WireError) as reaped:
            private.begin(store, credentials, token)
        assert reaped.value.code == "unauthorized"


def test_remembered_claude_bash_card_approves_the_identical_next_call(managed):
    project, workspace, config = managed
    configure(project, scenario="real-shape")
    with Service(workspace, sessions=config) as service:
        store = service._store
        runtime, owner, _ = _open(service, workspace, project)
        message = _post(store, runtime, owner, 0)
        _, card = _wait(store, message, terminal=False)
        with store.condition:
            (request,) = views.permission_requests(store, owner)["requests"]
        assert request["id"] == card
        assert request["action"] == {"kind": "command"}
        assert request["summary"] == "mkdir -p probe"
        assert request["detail"]["command"] == "mkdir -p probe"
        assert Path(request["detail"]["cwd"]).resolve() == project.resolve()
        assert request["suggestedRule"] == {
            "kind": "command",
            "command": "mkdir -p probe",
            "cwd": str(project.resolve()),
        }
        runtime.call(lambda manager: manager.decide(owner, card, "allow", remember=True))
        _closing_reply(store, _wait(store, message, terminal=True))
        message = _post(store, runtime, owner, 1)
        _closing_reply(store, _wait(store, message, terminal=True))
        with store.condition:
            rows = store.rows("SELECT state, rule FROM permission_requests ORDER BY created")
        assert [row["state"] for row in rows] == ["allowed", "allowed"]
        # The remembered rule settled the second call without a card.
        assert rows[0]["rule"] is not None and rows[1]["rule"] == rows[0]["rule"]
        runtime.call(lambda manager: manager.shutdown())


def _has_group(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _queued_child(project):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        record = next((row for row in wire(project) if "queued_mcp" in row), None)
        if record is not None:
            return record["pid"], record["queued_mcp"]["child_pid"]
        time.sleep(0.01)
    raise AssertionError("The synthetic peer never queued the MCP request")


@pytest.mark.parametrize("managed", ["acp_fake_queued_mcp.py"], indirect=True)
@pytest.mark.parametrize("ambiguous", [False, True], ids=["automatic", "owner-approved"])
def test_cancel_reaps_unread_mcp_before_settlement_and_reloads_for_next_delivery(
    managed,
    bindings,
    monkeypatch,
    ambiguous,
):
    project, workspace, config = managed
    configure(project, scenario="permit", replay=True, ambiguous=ambiguous)
    (project / "queued-guide.json").write_bytes(_guide_packet(project, 0))
    with Service(workspace, sessions=config) as service:
        store = service._store
        credentials = service._server.agent_credentials
        runtime, owner, session = _open(service, workspace, project)
        (original_token,) = bindings
        message = _post(store, runtime, owner, 0)
        if ambiguous:
            _, owner_card = _wait(store, message, terminal=False)
            runtime.call(lambda manager: manager.decide(owner, owner_card, "allow"))
        group, child = _queued_child(project)
        assert os.getpgid(child) == group
        terminal_fences = []
        original_event = SessionManager.event

        async def observe_terminal(manager, session_id, event):
            if event["kind"] == "ended" and not terminal_fences:
                with store.condition:
                    terminal_fences.append(
                        (
                            _has_group(group),
                            credentials.resolve(original_token) is not None,
                        )
                    )
            await original_event(manager, session_id, event)

        monkeypatch.setattr(SessionManager, "event", observe_terminal)
        assert runtime.call(lambda manager: manager.stop(session["id"]))
        assert _wait(store, message, terminal=True)["state"] == "cancelled"
        assert terminal_fences == [(False, False)]

        followup = _post(store, runtime, owner, 1)
        delivery, card = _wait(store, followup, terminal=False)
        with store.condition, pytest.raises(WireError) as stale:
            private.begin(store, credentials, original_token)
        assert stale.value.code == "unauthorized"
        assert not _has_group(group)
        recovered_tokens = len(bindings)
        assert recovered_tokens == 2
        new_token = bindings[-1]
        with store.condition:
            assert not store.rows("SELECT delivery FROM agent_operation_receipts")
            pending = private.begin(store, credentials, new_token)
            assert (pending.delivery, pending.session) == (delivery["id"], session["id"])
            private.finish(store, credentials, new_token, pending, _guide_packet(project, 1))
        runtime.call(lambda manager: manager.decide(owner, card, "allow"))
        reply = _closing_reply(store, _wait(store, followup, terminal=True))
        assert reply["guided"]["answersMessageId"] == followup
        assert reply["guided"]["planId"] == "plan-1"

        first, next_prompt = _prompts(project)
        assert first["pid"] == group
        assert next_prompt["pid"] != group
        assert next_prompt["input"]["params"]["sessionId"] == NATIVE_ID
        [load] = [
            row for row in wire(project) if row.get("input", {}).get("method") == "session/load"
        ]
        assert load["pid"] == next_prompt["pid"]
        assert load["input"]["params"]["sessionId"] == NATIVE_ID


@pytest.mark.parametrize("managed", ["acp_fake_queued_mcp.py"], indirect=True)
def test_ambiguous_private_tool_cannot_ask_owner_to_override_an_ineligible_frame(managed):
    project, workspace, config = managed
    configure(project, scenario="permit", ambiguous=True)
    (project / "queued-guide.json").write_bytes(_guide_packet(project, 0))
    with Service(workspace, sessions=config) as service:
        store = service._store
        runtime, owner, _ = _open(service, workspace, project, guide_enabled=False)
        message = _post(store, runtime, owner, 0)
        delivery = _wait(store, message, terminal=True)
        assert json.loads(delivery["allowed_ops"]) == ["answer"]
        _closing_reply(store, delivery)
        with store.condition:
            assert not store.rows("SELECT id FROM permission_requests")
            assert not store.rows(
                "SELECT delivery FROM agent_operation_receipts WHERE guide IS NOT NULL"
            )
        rows = wire(project)
        assert any(row.get("private_tool_rejected") is True for row in rows)
        assert not any("queued_mcp" in row for row in rows)
