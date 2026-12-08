"""Exercise frozen transition pairs and the ledger's durable authority checks."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import product

import pytest

from macpd.ledger import DeliveryItem, Ledger, transitions
from macpd.ledger.permissions import classify
from macpd.sessions.intake import Intake
from macpd.store.kernel import Principal, Store
from macpd.store.wire import WireError
from macpd.store.workspace import EndpointSeed, WorkspaceSeed, bootstrap_workspace


@pytest.fixture
def ledger_case(tmp_path):
    workspace = bootstrap_workspace(
        tmp_path / "workspace",
        seed=WorkspaceSeed(
            agents=tuple(EndpointSeed(f"agent-{i}", f"consumer-{i}", "member") for i in range(4))
        ),
    )
    folder = tmp_path / "project"
    folder.mkdir()
    now = [datetime(2026, 12, 4, 10, tzinfo=timezone.utc)]
    store = Store(workspace, None)
    with closing(store.database):
        ledger = Ledger(store, clock=lambda: now[0].isoformat())
        yield ledger, now, folder


def _session(case, kind="managed", index=0, *, passed=True):
    ledger, _, folder = case
    store = ledger.store
    owner = store.authenticate(store.workspace.human.token)
    endpoint = store.workspace.agents[index].endpoint_id
    return ledger.create_session(
        owner,
        connector="macp.fake",
        adapter="fake",
        kind=kind,
        endpoint=endpoint,
        conversation=store.workspace.room_id,
        name=endpoint,
        folder=str(folder),
        profile="neutral" if kind == "managed" else "own",
        permissions="ask",
        check_passed=passed,
        reason=None if passed else "launch-failed",
    )


def _post(case, principal, key, **extra):
    ledger, _, _ = case
    store = ledger.store
    payload = {
        "destination": {
            "kind": "room",
            "conversationId": store.workspace.room_id,
            "topicId": store.workspace.topic_id,
        },
        "body": {"text": "test"},
        "idempotencyKey": key,
        **extra,
    }
    with store.condition:
        _, receipt = store.post(principal, payload, frozenset())
    return receipt["messageId"]


def _item(case, session, key="first"):
    ledger, _, _ = case
    store = ledger.store
    owner = store.authenticate(store.workspace.human.token)
    message = _post(
        case, owner, f"{session['endpoint']}-{key}", intent="ask", mentions=[session["endpoint"]]
    )
    request = store.row("SELECT id FROM request_details WHERE message = ?", message)
    assert request is not None
    return DeliveryItem(message, request["id"])


def _delivery(case, session, key="first", *, kind="request"):
    ledger, now, _ = case
    item = _item(case, session, key)
    delivery = ledger.create_delivery(
        session["id"], kind, [item], (now[0] + timedelta(hours=1)).isoformat()
    )
    return delivery["id"], item


def _reply(case, session, item):
    ledger, _, _ = case
    endpoint = next(
        agent for agent in ledger.store.workspace.agents if agent.endpoint_id == session["endpoint"]
    )
    sender = ledger.store.authenticate(endpoint.token)
    return _post(
        case,
        sender,
        "answer",
        intent="say",
        mentions=[],
        replyTo=item.message,
        requestId=item.request,
    )


def _advance(case, delivery, state, **options):
    return case[0].advance_delivery(delivery, state, attester="manager", **options)


def _accepted(case, session):
    delivery, _ = _delivery(case, session)
    _advance(case, delivery, "queued")
    _advance(case, delivery, "delivered")
    return delivery


@pytest.mark.parametrize(
    "previous,target", tuple(product(transitions("delivery")["states"], repeat=2))
)
@pytest.mark.parametrize("adapter", ["managed", "attached"])
def test_delivery_state_pairs(ledger_case, previous, target, adapter):
    ledger, now, _ = ledger_case
    rules = transitions("delivery")
    legal = target in rules["states"][previous]["next"]
    if target == "declined":
        legal &= adapter in rules["guards"]["declined"]["adapters"]
    if target == "expired" and previous in {"delivered", "read"}:
        legal &= adapter in rules["guards"]["expiredAfterAcceptance"]["adapters"]

    session = _session(ledger_case, adapter, passed=target != "held")
    if target == "held" and adapter == "attached":
        ledger.advance_session(session["id"], "blocked", reason="restart-watch")
    delivery, item = _delivery(
        ledger_case, session, kind="decision" if target == "resolved" else "request"
    )
    ledger.store.run("UPDATE deliveries SET state = ? WHERE id = ?", previous, delivery)
    options = {}
    if target == "held":
        options["held_reason"] = "blocked"
    if target == "failed":
        options["failure"] = "no-reply"
    if target in {"answered", "resolved"} and legal:
        options["outcome_message"] = _reply(ledger_case, session, item)
    if target == "expired":
        now[0] += timedelta(hours=2)
        if previous in {"delivered", "read"} and legal:
            ledger.store.run(
                "INSERT INTO delivery_facts VALUES (?, 0, ?, ?, 'manager', NULL)",
                delivery,
                previous,
                "2026-12-04T10:00:00Z",
            )
            ledger.release_stalled_slot(delivery)
    if legal:
        assert _advance(ledger_case, delivery, target, **options)["state"] == target
    else:
        with pytest.raises(WireError, match="current state"):
            _advance(ledger_case, delivery, target, **options)
        assert ledger._delivery(delivery)["state"] == previous


@pytest.mark.parametrize(
    "previous,target", tuple(product(transitions("session")["states"], repeat=2))
)
@pytest.mark.parametrize("adapter", ["managed", "attached"])
def test_session_state_pairs(ledger_case, previous, target, adapter):
    ledger, now, _ = ledger_case
    legal = target in transitions("session")["states"][previous][adapter]
    session = _session(ledger_case, adapter)
    sid = session["id"]
    if adapter == "attached":
        ledger.record_attached_presence(sid, consent_granted=True, listening=True)
        ledger.advance_session(sid, "ready")
    delivery = _accepted(ledger_case, session)
    active = delivery if previous in {"working", "waiting-permission"} else None
    ledger.store.run(
        "UPDATE sessions SET state = ?, active_delivery = ? WHERE id = ?", previous, active, sid
    )

    if legal and target == "waiting-permission":
        ledger.open_permission(
            sid,
            delivery,
            tool_call="call",
            tool="Other",
            summary="Review",
            action="other",
            detail={},
            expires=(now[0] + timedelta(minutes=10)).isoformat(),
        )
        ledger.store.run("UPDATE sessions SET state = 'working' WHERE id = ?", sid)
    if (
        legal
        and adapter == "managed"
        and active
        and target not in {"working", "waiting-permission"}
    ):
        _advance(ledger_case, delivery, "cancelled", failure="interrupted")
    options = {"reason": "launch-failed"} if target == "blocked" else {}
    if legal:
        assert (
            ledger.advance_session(sid, target, delivery_id=delivery, **options)["state"] == target
        )
    else:
        with pytest.raises(WireError, match="current state"):
            ledger.advance_session(sid, target, delivery_id=delivery, **options)
        assert ledger._session(sid)["state"] == previous


def test_transactions_facts_and_concurrent_event_sequences(ledger_case):
    ledger, now, _ = ledger_case
    session = _session(ledger_case)
    item = _item(ledger_case, session)
    expires = (now[0] + timedelta(minutes=50)).isoformat()
    with pytest.raises(WireError):
        ledger.create_delivery(
            session["id"], "request", [item, DeliveryItem(item.message, "missing")], expires
        )
    assert ledger.store.rows("SELECT * FROM deliveries") == []
    delivery = ledger.create_delivery(session["id"], "request", [item], expires)["id"]
    _advance(ledger_case, delivery, "queued")
    _advance(ledger_case, delivery, "delivered")
    for ordinal in (0, 1):
        ledger.record_fact(delivery, ordinal, "opened", "manager")
        with pytest.raises(WireError):
            ledger.record_fact(delivery, ordinal, "opened", "manager")
    for ordinal in (None, -1, 2, True):
        with pytest.raises(WireError):
            ledger.record_fact(delivery, ordinal, "opened", "manager")

    def fault(phase):
        if phase == "ledger_before_commit":
            raise RuntimeError("fail before commit")

    ledger.store.fault = fault
    with pytest.raises(RuntimeError, match="before commit"):
        ledger.append_event(delivery, "text", {"block": "rolled back"})
    ledger.store.fault = None
    other_store = Store(ledger.store.workspace, None)
    with closing(other_store.database), ThreadPoolExecutor(max_workers=8) as pool:
        other = Ledger(other_store)
        sequences = list(
            pool.map(
                lambda i: (ledger if i % 2 else other).append_event(
                    delivery, "text", {"block": str(i)}
                )["seq"],
                range(40),
            )
        )
    assert sorted(sequences) == list(range(1, 41))
    ended = ledger.append_event(delivery, "ended", {"outcome": "completed"})
    assert ended["seq"] == 41
    for kind, payload in [("text", {"block": "late"}), ("ended", {"outcome": "completed"})]:
        with pytest.raises(WireError):
            ledger.append_event(delivery, kind, payload)
    _advance(ledger_case, delivery, "failed", failure="no-reply")
    with pytest.raises(WireError):
        ledger.append_event(delivery, "text", {"block": "late"})


def test_slot_limits_and_evidence_guards(ledger_case):
    ledger, _, _ = ledger_case
    running = []
    for index in range(3):
        session = _session(ledger_case, index=index)
        running.append(_accepted(ledger_case, session))
        with pytest.raises(WireError):
            ledger.advance_session(session["id"], "waiting-permission", delivery_id=running[-1])
        ledger.advance_session(session["id"], "working", delivery_id=running[-1])
        with pytest.raises(WireError):
            ledger.advance_session(session["id"], "ready")
    session = _session(ledger_case, index=3)
    delivery, _ = _delivery(ledger_case, session)
    with pytest.raises(WireError):
        _advance(ledger_case, delivery, "queued")
    _advance(ledger_case, delivery, "held", held_reason="slot")
    _advance(ledger_case, running[0], "cancelled", failure="interrupted")
    _advance(ledger_case, delivery, "pending")
    _advance(ledger_case, delivery, "queued")
    waiting, _ = _delivery(ledger_case, session, "again")
    _advance(ledger_case, waiting, "held", held_reason="outstanding")


def test_bad_turn_events_and_uncommitted_reply_are_atomic(ledger_case):
    ledger, _, _ = ledger_case
    session = _session(ledger_case)
    delivery = _accepted(ledger_case, session)
    for kind, payload in (
        ("text", {}),
        ("ended", {}),
        ("usage", {"source": "adapter", "scope": "turn"}),
        ("activity", {}),
        ("accepted", {"evidence": "read"}),
    ):
        with pytest.raises(WireError):
            ledger.append_event(delivery, kind, payload)
    assert ledger.store.rows("SELECT * FROM turn_events") == []
    assert ledger._delivery(delivery)["usage"] is None
    _advance(ledger_case, delivery, "read")
    with pytest.raises(WireError):
        _advance(ledger_case, delivery, "answered", outcome_message="missing")
    with pytest.raises(WireError):
        _advance(ledger_case, delivery, "failed", failure="made-up")
    assert ledger._delivery(delivery)["state"] == "read"


def test_permission_owner_exact_rule_revoke_and_expiry(ledger_case):
    ledger, now, folder = ledger_case
    session = _session(ledger_case)
    sid = session["id"]
    delivery = _accepted(ledger_case, session)
    ledger.advance_session(sid, "working", delivery_id=delivery)
    human = ledger.store.authenticate(ledger.store.workspace.human.token)
    fake_human = Principal(session["endpoint"], "owner", None)

    def card(call, command="git status"):
        return ledger.open_permission(
            sid,
            delivery,
            tool_call=call,
            tool="Bash",
            action="command",
            summary="Check status",
            detail={"command": command, "cwd": str(folder)},
            expires=(now[0] + timedelta(minutes=2))
            .astimezone(timezone(timedelta(hours=3)))
            .isoformat(),
        )

    first = card("first")
    assert first["expires"].endswith("Z")
    assert ledger._session(sid)["state"] == "waiting-permission"
    with pytest.raises(WireError) as error:
        ledger.decide_permission(fake_human, first["id"], "allow")
    assert error.value.status == 403
    decision = ledger.decide_permission(human, first["id"], "allow", remember=True)
    with pytest.raises(WireError):
        ledger.decide_permission(human, first["id"], "deny")
    assert decision["state"] == "allowed" and decision["rule"]
    assert card("identical")["rule"] == decision["rule"]
    assert card("longer", "git status --short")["state"] == "pending"
    with pytest.raises(WireError):
        ledger.revoke_rule(fake_human, decision["rule"])
    ledger.revoke_rule(human, decision["rule"])
    last = card("after-revoke")
    now[0] += timedelta(minutes=2)
    assert ledger.decide_permission(human, last["id"], "allow")["state"] == "expired"
    assert [row["tool_call"] for row in ledger.expire_permissions()] == ["longer"]
    assert ledger._session(sid)["state"] == "working"


def test_edit_rules_reject_unknown_multipath_protected_and_aliased_targets(ledger_case):
    _, _, folder = ledger_case

    def rule(path, *, tool="Write", other_input=None):
        detail = {"path": str(path)}
        native = {"file_path": str(path)} if other_input is None else other_input
        record, match = classify(str(folder), tool, "edit", detail, native)
        assert record["action"]["kind"] == ("edit" if match else "other")
        return match

    assert rule(folder / "new.txt") == {"kind": "edit", "folder": str(folder.resolve())}
    assert rule(folder / "new.txt", tool="MultiEdit") is None
    assert (
        rule(
            folder / "new.txt",
            other_input={"file_path": str(folder / "new.txt"), "paths": ["other"]},
        )
        is None
    )
    for name in (".git/config", ".claude/settings.json", ".mcp.json", ".zshrc"):
        assert rule(folder / name) is None
    outside = folder.parent / "other"
    outside.mkdir()
    (folder / "escape").symlink_to(outside, target_is_directory=True)
    assert rule(folder / "escape" / "new.txt") is None
    (folder / "good").mkdir()
    (folder / "good-alias").symlink_to("good", target_is_directory=True)
    assert rule(folder / "good-alias" / "new.txt") is not None
    (folder / ".git").mkdir()
    (folder / ".git" / "bridge").symlink_to(folder / "good", target_is_directory=True)
    (folder / "protected-bridge").symlink_to(folder / ".git" / "bridge", target_is_directory=True)
    assert rule(folder / "protected-bridge" / "new.txt") is None
    (folder / "alias").symlink_to(folder / ".git", target_is_directory=True)
    assert rule(folder / "alias" / "config") is None
    shared = folder / "shared"
    shared.write_text("shared")
    os.link(shared, outside / "hardlink")
    assert rule(shared) is None


def test_edit_rules_protect_dot_paths_inside_the_project_only(tmp_path):
    def rule(folder, path):
        detail = {"path": str(path)}
        return classify(str(folder), "Write", "edit", detail, {"file_path": str(path)})[1]

    nested = tmp_path / ".worktrees" / ".cache" / "project"
    nested.mkdir(parents=True)
    for folder in (tmp_path, nested):
        for name in (".kiro/steering/x.md", ".github/workflows/ci.yml", "src/.env"):
            assert rule(folder, folder / name) is None
        assert rule(folder, folder / "src" / "main.py") == {
            "kind": "edit",
            "folder": str(folder.resolve()),
        }
    # A relative link's ".." is a step up the walk, not a dot path, and cannot leave the project.
    (nested / "docs").mkdir()
    (nested / "docs" / "up").symlink_to("../src", target_is_directory=True)
    assert rule(nested, nested / "docs" / "up" / "main.py") is not None
    (nested / "out").symlink_to("../elsewhere", target_is_directory=True)
    assert rule(nested, nested / "out" / "main.py") is None
    # The project folder's own path is checked against the explicit list only.
    inside_git = tmp_path / ".git" / "project"
    inside_git.mkdir(parents=True)
    assert rule(inside_git, inside_git / "main.py") is None


def test_usage_retains_source_scope_and_nullable_counters(ledger_case):
    ledger, _, _ = ledger_case
    delivery = _accepted(ledger_case, _session(ledger_case))
    figures = {
        "inputTokens": 21,
        "outputTokens": None,
        "cacheReadTokens": 0,
        "cacheWriteTokens": None,
        "contextTokens": 123,
        "costUsd": 0.25,
    }
    event = ledger.append_event(
        delivery,
        "usage",
        {"figures": {**figures, "future": 7}, "source": "fake", "scope": "snapshot", "future": {}},
    )
    assert event["usage"] == {"figures": figures, "source": "fake", "scope": "snapshot"}
    assert event["at"] == "2026-12-04T10:00:00.000Z"
    row = ledger._delivery(delivery)
    assert (row["usage_source"], row["usage_scope"]) == ("fake", "snapshot")
    assert json.loads(row["usage"]) == figures


@pytest.mark.parametrize("failure", ["app-quit", "service-restart"])
def test_managed_shutdown_fails_only_handed_work(ledger_case, failure):
    ledger, _, folder = ledger_case
    store = ledger.store
    owner = store.authenticate(store.workspace.human.token)
    target = store.workspace.agents[0].endpoint_id
    with store.condition:
        store.add_direct("shutdown-dm", "shutdown-topic", (owner.endpoint_id, target))
    ledger.create_session(
        owner,
        connector="macp.fake",
        adapter="fake",
        kind="managed",
        endpoint=target,
        conversation="shutdown-dm",
        name="Shutdown",
        folder=str(folder),
        profile="neutral",
        permissions="ask",
        check_passed=True,
        native_id="native",
    )
    with store.condition:
        store.post(
            owner,
            {
                "destination": {
                    "kind": "direct",
                    "conversationId": "shutdown-dm",
                    "topicId": "shutdown-topic",
                },
                "body": {"text": "Please act."},
                "idempotencyKey": "shutdown",
                "intent": "ask",
                "mentions": [],
            },
            frozenset(),
        )
    intake = Intake(ledger)
    (delivery,) = intake.ingest()
    assert intake.schedule()[0]["id"] == delivery["id"]
    with pytest.raises(WireError):
        _advance(ledger_case, delivery["id"], "failed", failure=failure)
    assert ledger._delivery(delivery["id"])["state"] == "queued"
    assert ledger.claim_managed_handoff(delivery["id"])
    assert not ledger.claim_managed_handoff(delivery["id"])
    terminal = _advance(ledger_case, delivery["id"], "failed", failure=failure)
    assert (terminal["state"], terminal["failure"]) == ("failed", failure)


def test_managed_direct_intake_holds_authenticated_agent_ask(ledger_case):
    ledger, _, folder = ledger_case
    store = ledger.store
    owner = store.authenticate(store.workspace.human.token)
    author, target = store.workspace.agents[:2]
    with store.condition:
        store.add_direct("agent-dm", "agent-topic", (author.endpoint_id, target.endpoint_id))
        with store.write():
            store.run(
                "INSERT INTO membership VALUES ('agent-dm', ?, 1, 1, 1, 0)", owner.endpoint_id
            )
    ledger.create_session(
        owner,
        connector="macp.fake",
        adapter="fake",
        kind="managed",
        endpoint=target.endpoint_id,
        conversation="agent-dm",
        name="Target",
        folder=str(folder),
        profile="neutral",
        permissions="ask",
        check_passed=True,
        native_id="native",
    )
    with store.condition:
        with store.write():
            store.run(
                "DELETE FROM membership WHERE conversation = 'agent-dm' AND endpoint = ?",
                owner.endpoint_id,
            )
        store.post(
            store.authenticate(author.token),
            {
                "destination": {
                    "kind": "direct",
                    "conversationId": "agent-dm",
                    "topicId": "agent-topic",
                },
                "body": {"text": "Please act."},
                "idempotencyKey": "agent-ask",
                "intent": "ask",
                "mentions": [],
            },
            frozenset(),
        )
    intake = Intake(ledger)
    (delivery,) = intake.ingest()
    assert (delivery["state"], delivery["held_reason"]) == ("held", "agent-budget")
    assert intake.ingest() == intake.schedule() == []
    with pytest.raises(WireError):
        _advance(ledger_case, delivery["id"], "pending")
