"""Exercise authorised guide staging and atomic managed answer settlement."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from macpd.agentops import OperationError
from macpd.agentops.handler import Handler, active_delivery, apply_to_store
from macpd.guides import NATIVE_GUIDE_MARKER, guide_steps, parse_native_reply
from macpd.ledger import DeliveryItem, Ledger
from macpd.store.kernel import Store
from macpd.store.wire import WireError
from macpd.store.workspace import bootstrap_workspace


@pytest.fixture
def case(tmp_path, request):
    workspace = bootstrap_workspace(tmp_path / "workspace")
    folder = tmp_path / "project"
    folder.mkdir()
    store = Store(workspace, None)
    with closing(store.database):
        ledger = Ledger(store)
        owner = store.authenticate(workspace.human.token)
        endpoint = workspace.agents[0].endpoint_id
        conversation = workspace.room_id
        if getattr(request, "param", "room") == "direct":
            endpoint = "managed-agent"
            conversation = "manager-direct"
            with store.condition:
                store.ensure_direct_endpoint(endpoint, conversation, "manager-topic", guided=True)
        session = ledger.create_session(
            owner,
            connector="macp.fake",
            adapter="fake",
            kind="managed",
            endpoint=endpoint,
            conversation=conversation,
            name=endpoint,
            folder=str(folder),
            profile="neutral",
            permissions="ask",
            check_passed=True,
        )
        yield ledger, session, folder


def _turn(case, key="ask", *, allowed_ops=("answer", "start_guide"), read=True):
    ledger, session, _ = case
    store = ledger.store
    conversation = session["conversation"]
    topic = store.row("SELECT id FROM topics WHERE conversation = ?", conversation)["id"]
    kind = "room" if conversation == store.workspace.room_id else "direct"
    with store.condition:
        _, message = store.post(
            store.authenticate(store.workspace.human.token),
            {
                "idempotencyKey": key,
                "intent": "ask",
                "mentions": [session["endpoint"]] if kind == "room" else [],
                "destination": {"kind": kind, "conversationId": conversation, "topicId": topic},
                "body": {
                    "text": "Please review these excerpts: alpha on line one; beta on line two."
                },
            },
            frozenset(),
        )
    row = store.row("SELECT id FROM request_details WHERE message = ?", message["messageId"])
    item = DeliveryItem(message["messageId"], row["id"])
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    delivery = ledger.create_delivery(
        session["id"], "request", [item], expires, allowed_ops=allowed_ops
    )["id"]
    ledger.advance_delivery(delivery, "queued", attester="manager")
    ledger.advance_delivery(delivery, "delivered", attester="manager")
    ledger.advance_session(session["id"], "working", delivery_id=delivery)
    if read:
        ledger.advance_delivery(delivery, "read", attester="manager")
    return delivery, item


def _plan(source=None):
    return {
        "kind": "drill",
        "plan": {
            "kind": "start",
            "mode": "drill",
            "planId": "review",
            "revision": 1,
            "fallback": "Please read the staged notes.",
            "source": source or {"request": True},
            "steps": [
                {"stepId": "first", "text": "Consider changing the first line.", "quote": "alpha"},
                {"stepId": "second", "text": "Reorder the terms.", "quote": "beta"},
            ],
        },
    }


def _apply(case, delivery, op, payload, *, via=None, key="", store=None):
    ledger, session, _ = case
    return apply_to_store(
        store or ledger.store,
        session["id"],
        delivery,
        op,
        payload,
        key,
        via or ("manager" if op == "answer" else "mcp"),
    )


def _error(code, function, *args, **options):
    with pytest.raises(OperationError) as caught:
        function(*args, **options)
    assert caught.value.code == code


@pytest.mark.parametrize("case", ["room", "direct"], indirect=True)
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_stage_then_answer_through_shared_handler(case, depth):
    ledger, session, folder = case
    store = ledger.store
    delivery, item = _turn(case)
    first = folder / "review.txt"
    first.write_text("file one: alpha")
    alias = folder / "alias.txt"
    alias.symlink_to(first.name)
    second = folder / "more.txt"
    second.write_text("file two: beta")
    guide = _plan({"file": alias.name})
    root, other = guide["plan"]["steps"]
    other["source"] = {"file": second.name}
    if depth >= 2:
        child = {
            "stepId": "child",
            "text": "Check the second file.",
            "quote": "two",
            "source": {"file": second.name},
        }
        root["children"] = [child]
        if depth == 3:
            child["children"] = [
                {"stepId": "leaf", "text": "Return to the plan source.", "quote": "one"}
            ]
    guide["sources"] = [
        {"path": alias.name, "excerpt": "file one: alpha"},
        {"path": second.name, "excerpt": "file two: beta"},
    ]
    assert active_delivery(store, session["id"]) == delivery
    assert _apply(case, delivery, "start_guide", guide) == {"message_id": None}
    assert ledger._delivery(delivery)["state"] == "read"
    assert store.row("SELECT count(*) AS n FROM messages")["n"] == 1
    assert store.row("SELECT count(*) AS n FROM external_sources")["n"] == 2
    first.unlink()
    second.write_text("rewritten")
    assert _apply(case, delivery, "start_guide", guide, key="different") == {"message_id": None}
    changed = {**guide, "plan": {**guide["plan"], "planId": "changed"}}
    _error("already_answered", _apply, case, delivery, "start_guide", changed)

    text = {"text": "Here is the review I finished."}
    result = asyncio.run(
        Handler(store).apply(session["id"], delivery, "answer", text, "", "manager")
    )
    assert result["message_id"] is not None
    sqlite_row = store.row(
        "SELECT payload, parent FROM messages WHERE id = ?", result["message_id"]
    )
    posted = json.loads(sqlite_row["payload"])
    assert sqlite_row["parent"] == item.message
    assert posted["destination"]["conversationId"] == session["conversation"]
    assert posted["senderEndpointId"] == session["endpoint"]
    if posted["destination"]["kind"] == "direct":
        unrelated = store.authenticate(store.workspace.agents[1].token)
        with pytest.raises(WireError):
            store.message_row(unrelated, result["message_id"])
    assert posted["body"]["text"] == text["text"]
    assert posted["body"]["guided"]["answersMessageId"] == item.message
    steps = guide_steps(posted["body"]["guided"]["steps"], mode="drill")
    expected = [("first", alias.name, "file one: alpha", "alpha")]
    if depth >= 2:
        expected.append(("child", second.name, "file two: beta", "two"))
    if depth == 3:
        expected.append(("leaf", alias.name, "file one: alpha", "one"))
    expected.append(("second", second.name, "file two: beta", "beta"))
    assert [step["stepId"] for step in steps] == [step_id for step_id, *_ in expected]
    for step, (_, path, excerpt, quote) in zip(steps, expected, strict=True):
        anchor = step["anchor"]
        source = anchor["source"]
        assert source["locator"] == f"file:{path}"
        assert anchor["quote"] == excerpt[anchor["start"] : anchor["end"]] == quote
        assert (
            store.external_preview(
                store.authenticate(store.workspace.human.token),
                result["message_id"],
                source["sourceId"],
                source["revision"],
            )["text"]
            == excerpt
        )
    assert ledger._delivery(delivery)["outcome_message"] == result["message_id"]
    assert ledger._delivery(delivery)["state"] == "answered"
    assert ledger._delivery(delivery)["slot_released"] == 1
    assert (
        store.row("SELECT resolution_message FROM request_details WHERE id = ?", item.request)[
            "resolution_message"
        ]
        == result["message_id"]
    )
    assert active_delivery(store, session["id"]) is None
    _error("request_closed", _apply, case, delivery, "start_guide", guide)

    with closing(Store(store.workspace, None).database) as database:
        assert database.execute("SELECT count(*) FROM agent_operation_receipts").fetchone()[0] == 2
    reopened = Store(store.workspace, None)
    with closing(reopened.database):
        assert _apply(case, delivery, "answer", text, key="new", store=reopened) == result
        _error(
            "already_answered",
            _apply,
            case,
            delivery,
            "answer",
            {"text": "Changed"},
            store=reopened,
        )
        assert reopened.row("SELECT count(*) AS n FROM messages")["n"] == 2


@pytest.mark.parametrize("fault_phase", ["agent_ops_after_post", "agent_ops_before_commit"])
def test_answer_crash_rolls_back_every_effect_and_retries_after_reopen(case, fault_phase):
    ledger, _, _ = case
    store = ledger.store
    delivery, item = _turn(case)

    def fail(phase):
        if phase == fault_phase:
            raise RuntimeError("write interrupted")

    store.fault = fail
    with pytest.raises(RuntimeError, match="write interrupted"):
        _apply(case, delivery, "answer", {"text": "answer"})
    store.database.close()
    reopened = Store(store.workspace, None)
    with closing(reopened.database):
        assert reopened.row("SELECT count(*) AS n FROM messages")["n"] == 1
        assert (
            reopened.row("SELECT resolved FROM request_details WHERE id = ?", item.request)[
                "resolved"
            ]
            is None
        )
        assert reopened.row("SELECT count(*) AS n FROM agent_operation_receipts")["n"] == 0
        assert (
            reopened.row(
                "SELECT count(*) AS n FROM delivery_facts WHERE delivery = ? AND fact = 'answered'",
                delivery,
            )["n"]
            == 0
        )
        assert Ledger(reopened)._delivery(delivery)["state"] == "read"
        assert _apply(case, delivery, "answer", {"text": "answer"}, store=reopened)["message_id"]


def test_authority_and_narrowed_grants(case):
    ledger, session, _ = case
    delivery, _ = _turn(case, allowed_ops=None, read=False)
    _error("wrong_operation", _apply, case, delivery, "answer", {"text": "reply"}, via="mcp")
    _error("wrong_operation", _apply, case, delivery, "answer", {"text": "reply"})
    _error("wrong_operation", _apply, case, delivery, "start_guide", _plan())
    _error("unsupported", _apply, case, delivery, "answer", {"text": "reply"}, via="spool")
    _error(
        "unknown_request",
        apply_to_store,
        ledger.store,
        "different-session",
        delivery,
        "answer",
        {"text": "reply"},
        "",
        "manager",
    )
    ledger.advance_delivery(delivery, "read", attester="manager")
    _error(
        "invalid_payload", _apply, case, delivery, "answer", {"text": "reply", "request": "forged"}
    )
    _error("invalid_payload", _apply, case, delivery, "answer", {"text": "   "})
    _error(
        "wrong_operation",
        _apply,
        case,
        delivery,
        "answer",
        {
            "text": "reply",
            "guide": _plan()["plan"],
        },
    )
    ledger.advance_delivery(delivery, "cancelled", attester="manager")
    ledger.advance_session(session["id"], "ready")
    next_delivery, _ = _turn(case, key="next", allowed_ops=("start_guide",))
    _error("request_closed", _apply, case, delivery, "answer", {"text": "late"})
    _error("wrong_operation", _apply, case, next_delivery, "answer", {"text": "reply"})


def test_native_settlement_fences_new_mcp_calls(case):
    ledger, session, _ = case
    delivery, _ = _turn(case)
    assert _apply(case, delivery, "start_guide", _plan()) == {"message_id": None}
    ledger.append_event(delivery, "ended", {"outcome": "completed"})
    assert active_delivery(ledger.store, session["id"]) is None
    _error("request_closed", _apply, case, delivery, "start_guide", _plan())
    _error("request_closed", _apply, case, delivery, "start_guide", {"kind": "drill", "plan": []})
    assert _apply(case, delivery, "answer", {"text": "closing text"})["message_id"]


def test_file_scope_and_invalid_excerpts(case):
    ledger, session, folder = case
    delivery, _ = _turn(case)
    outside = folder.parent / "also-configured"
    outside.mkdir()
    path = outside / "source.txt"
    path.write_text("alpha and beta")
    (folder / "link.txt").symlink_to(path)
    ledger.store.run(
        "UPDATE sessions SET extra_folders = ? WHERE id = ?",
        json.dumps([str(outside)]),
        session["id"],
    )
    for attempted in (str(path), f"../{outside.name}/{path.name}", "link.txt"):
        guide = _plan({"file": attempted})
        guide["sources"] = [{"path": attempted, "excerpt": "alpha and beta"}]
        _error("source_outside_folder", _apply, case, delivery, "start_guide", guide)
    inside = folder / "valid.txt"
    inside.write_text("alpha and beta; alpha and beta")
    guide = _plan({"file": inside.name})
    guide["sources"] = [{"path": inside.name, "excerpt": "alpha and beta"}]
    _error("invalid_plan", _apply, case, delivery, "start_guide", guide)
    inside.write_text("alpha and beta")
    guide["sources"][0]["excerpt"] = "made up excerpt"
    _error("invalid_plan", _apply, case, delivery, "start_guide", guide)
    guide = _plan()
    guide["plan"]["steps"][0]["quote"] = "absent"
    _error("invalid_plan", _apply, case, delivery, "start_guide", guide)
    guide = _plan()
    guide["kind"] = "walkthrough"
    _error("invalid_plan", _apply, case, delivery, "start_guide", guide)
    assert ledger.store.row("SELECT count(*) AS n FROM agent_operation_receipts")["n"] == 0
    assert ledger.store.row("SELECT count(*) AS n FROM external_sources")["n"] == 0


@pytest.mark.parametrize(
    "reason", ["unauthorised-file", "unmatched-quote", "duplicate-id", "single-drill-root"]
)
def test_handler_rejects_invalid_nested_drill_without_binding_sources(case, reason):
    ledger, _, folder = case
    delivery, _ = _turn(case)
    (folder / "review.txt").write_text("alpha beta details")
    guide = _plan({"file": "review.txt"})
    guide["sources"] = [{"path": "review.txt", "excerpt": "alpha beta details"}]
    roots = guide["plan"]["steps"]
    leaf = {"stepId": "leaf", "text": "Check details.", "quote": "details"}
    roots[0]["children"] = [
        {"stepId": "child", "text": "Check beta.", "quote": "beta", "children": [leaf]}
    ]
    if reason == "unauthorised-file":
        (folder / "unpinned.txt").write_text("details")
        leaf["source"] = {"file": "unpinned.txt"}
    elif reason == "unmatched-quote":
        leaf["quote"] = "missing"
    elif reason == "duplicate-id":
        leaf["stepId"] = roots[1]["stepId"]
    elif reason == "single-drill-root":
        roots.pop()

    _error("invalid_plan", _apply, case, delivery, "start_guide", guide)
    assert not ledger.store.rows("SELECT id FROM external_sources")
    assert not ledger.store.rows("SELECT delivery FROM agent_operation_receipts")


def test_file_source_extension_stays_out_of_legacy_marker(case):
    ledger, session, _ = case
    _, item = _turn(case)
    raw = ledger.store.row("SELECT payload FROM messages WHERE id = ?", item.message)["payload"]
    request = json.loads(raw)
    plan = _plan({"file": "example.txt"})["plan"]
    reply = parse_native_reply(
        f"{NATIVE_GUIDE_MARKER}\n{json.dumps(plan)}",
        request=request,
        guide_endpoint_id=session["endpoint"],
    )
    assert reply.body == {"text": plan["fallback"]}
    assert reply.sources == ()


def test_guide_fault_and_expiry_leave_no_receipt_or_sources(case):
    ledger, session, folder = case
    store = ledger.store
    delivery, _ = _turn(case)
    path = folder / "source.txt"
    path.write_text("alpha and beta")
    plan = _plan({"file": path.name})
    plan["sources"] = [{"path": path.name, "excerpt": "alpha and beta"}]

    def fail(phase):
        if phase == "agent_ops_before_commit":
            raise RuntimeError("write interrupted")

    store.fault = fail
    with pytest.raises(RuntimeError, match="write interrupted"):
        _apply(case, delivery, "start_guide", plan)
    reopened = Store(store.workspace, None)
    with closing(reopened.database):
        assert reopened.row("SELECT count(*) AS n FROM external_sources")["n"] == 0
        assert reopened.row("SELECT count(*) AS n FROM agent_operation_receipts")["n"] == 0
        assert Ledger(reopened)._delivery(delivery)["state"] == "read"
    store.fault = None
    store.run("UPDATE deliveries SET expires = '2000-01-01T00:00:00Z' WHERE id = ?", delivery)
    _error("request_closed", _apply, case, delivery, "start_guide", {"kind": "drill", "plan": []})
    assert active_delivery(store, session["id"]) is None
