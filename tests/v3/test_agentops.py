"""Exercise authorised guide staging and atomic managed answer settlement."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from macpd.agentops import OperationError
from macpd.agentops.handler import Handler, active_delivery, apply_to_store
from macpd.guides import (
    NATIVE_GUIDE_MARKER,
    PlanError,
    guide_steps,
    parse_native_reply,
    validate_plan,
)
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


_REVIEW = "Please review these excerpts: alpha on line one; beta on line two."
_FOLDERS = "Walk me through the folders you created here, one step per folder."


def _turn(case, key="ask", *, allowed_ops=("answer", "start_guide"), read=True, text=_REVIEW):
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
                "body": {"text": text},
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
    return caught.value.detail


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
        detail = _error("source_outside_folder", _apply, case, delivery, "start_guide", guide)
        assert detail == "sources[0].path is outside the session folder or unreadable."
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


_FOLDER_NAMES = ("alpha", "beta", "gamma", "delta")


def _folder_walkthrough(**plan):
    """A plan of the shape the tool description gives for a walkthrough of folders."""
    steps = [
        {"stepId": name, "text": f"Open the {name} folder. It is empty."} for name in _FOLDER_NAMES
    ]
    base = {
        "kind": "start",
        "mode": "walkthrough",
        "planId": "folders",
        "revision": 1,
        "fallback": "Each of the four folders in turn: alpha, beta, gamma and delta.",
        "source": {"request": True},
        "steps": steps,
    }
    return {"kind": "walkthrough", "plan": {**base, **plan}}


def _folders(folder):
    for name in _FOLDER_NAMES:
        (folder / name).mkdir()


# Reconstructions of the three layouts an agent sent for "walk me through the folders you
# created here, one step per folder", each refused with a bare invalid_plan before this fix.
_REFUSED_FOLDER_SHAPES = [
    pytest.param(
        lambda folder: {
            "kind": "walkthrough",
            "plan": {
                "title": "Folders created here",
                "steps": [
                    {"title": name, "description": f"The {name} folder."} for name in _FOLDER_NAMES
                ],
            },
        },
        "plan is missing kind, mode, planId, revision, fallback, source and has unexpected "
        "title. A plan has exactly kind, mode, planId, revision, fallback, source and steps.",
        id="free-form-plan",
    ),
    pytest.param(
        lambda folder: {
            **_folder_walkthrough(source={"file": str(folder / "alpha")}),
            "sources": [
                {"path": str(folder / name), "excerpt": f"{name}/"} for name in _FOLDER_NAMES
            ],
        },
        "sources[0].path is a folder. A source must be a file. For a walkthrough of folders, "
        'use plan.source {"request": true}, no sources, and one plain-text step per folder.',
        id="folders-as-sources",
    ),
    pytest.param(
        lambda folder: _folder_walkthrough(
            source={"folder": "."},
            steps=[
                {"stepId": name, "text": f"The {name} folder.", "path": name}
                for name in _FOLDER_NAMES
            ],
        ),
        'plan.source must be {"request": true} for the user\'s message, '
        '{"url": "<URL copied from the message>"} or {"file": "<path>"} with that file in '
        'sources. A folder cannot be a source: for a walkthrough of folders, use {"request": '
        "true}, no sources, and one plain-text step per folder.",
        id="folder-selector",
    ),
]


@pytest.mark.parametrize(("build", "expected"), _REFUSED_FOLDER_SHAPES)
def test_refused_folder_walkthroughs_say_what_is_wrong_and_what_is_accepted(case, build, expected):
    ledger, _, folder = case
    _folders(folder)
    delivery, _ = _turn(case, text=_FOLDERS)
    detail = _error("invalid_plan", _apply, case, delivery, "start_guide", build(folder))
    assert detail == expected
    assert len(detail) <= 512 and str(folder) not in detail
    assert ledger.store.row("SELECT count(*) AS n FROM agent_operation_receipts")["n"] == 0


def test_folder_walkthrough_with_plain_steps_stages_and_answers(case):
    ledger, session, folder = case
    _folders(folder)
    delivery, item = _turn(case, text=_FOLDERS)
    assert _apply(case, delivery, "start_guide", _folder_walkthrough()) == {"message_id": None}
    result = _apply(case, delivery, "answer", {"text": "Four empty folders, one step each."})
    store = ledger.store
    owner = store.authenticate(store.workspace.human.token)
    with store.condition:
        body = store.present(owner, store.message_row(owner, result["message_id"]))["body"]
    guided = body["guided"]
    assert guided["answersMessageId"] == item.message
    assert guided["source"]["kind"] == "message"
    assert [step["stepId"] for step in guided["steps"]] == list(_FOLDER_NAMES)
    assert all("anchor" not in step for step in guided["steps"])


def _refusal(plan=None, **fields):
    payload = _folder_walkthrough(**(plan or {}))
    return {**payload, **fields}


def _filed(steps, *, sources=None, source="notes.txt"):
    payload = _folder_walkthrough(source={"file": source}, steps=steps)
    payload["sources"] = sources or [{"path": "notes.txt", "excerpt": "alpha beta alpha"}]
    return payload


_STEP = {"stepId": "one", "text": "Read it."}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param({"kind": "walkthrough", "plan": []}, "plan must be a JSON object.", id="list"),
        pytest.param(_refusal({"kind": "offer"}), 'plan.kind must be "start".', id="offer"),
        pytest.param(_refusal({"mode": "drill"}), "plan.mode must be the same as kind", id="mode"),
        pytest.param(_refusal({"revision": 0}), "plan.revision must be a positive", id="rev"),
        pytest.param(_refusal({"fallback": " "}), "plan.fallback must be nonempty", id="fb"),
        pytest.param(_refusal({"fallback": "a\0"}), "plan.fallback must not contain", id="nul"),
        pytest.param(
            _refusal({"planId": "has space"}), "plan.planId must be an ASCII identifier", id="id"
        ),
        pytest.param(_refusal({"steps": []}), "plan.steps must be a list of 1 to 32", id="none"),
        pytest.param(_refusal({"steps": ["one"]}), "plan.steps[0] must be an object.", id="str"),
        pytest.param(_refusal({"steps": [_STEP, _STEP]}), "plan.steps[1].stepId repeats", id="dup"),
        pytest.param(
            _refusal({"steps": [{**_STEP, "children": [{"stepId": "two", "text": " "}]}]}),
            "plan.steps[0].children[0].text must be nonempty text.",
            id="child-text",
        ),
        pytest.param(
            _refusal(
                {
                    "steps": [
                        {
                            **_STEP,
                            "children": [
                                {
                                    "stepId": "two",
                                    "text": "Two.",
                                    "children": [
                                        {
                                            "stepId": "three",
                                            "text": "Three.",
                                            "children": [{"stepId": "four", "text": "Four."}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ),
            "plan.steps[0].children[0].children[0].children is too deep.",
            id="deep",
        ),
        pytest.param(
            _refusal({"steps": [{**_STEP, "title": "One", "x y": 1}]}),
            "plan.steps[0] has unsupported title, 1 other. A step has stepId and text",
            id="extra",
        ),
        pytest.param(
            _refusal({"steps": [{**_STEP, "quote": "absent"}]}),
            "plan.steps[0].quote must be copied exactly from the user's message",
            id="quote",
        ),
        pytest.param(
            _refusal({"steps": [{**_STEP, "quote": "folders", "fragment": "L1"}]}),
            "plan.steps[0].fragment is only for URL sources.",
            id="message-fragment",
        ),
        pytest.param(
            _refusal({"steps": [{**_STEP, "fragment": "L1"}]}),
            "plan.steps[0].fragment needs a quote.",
            id="bare-fragment",
        ),
        pytest.param(
            {
                **_refusal({"mode": "drill", "steps": [_STEP, {**_STEP, "stepId": "two"}]}),
                "kind": "drill",
            },
            "plan.steps[0] needs a quote: every drill step quotes its source.",
            id="drill-quote",
        ),
        pytest.param(
            _refusal({"source": {"file": "notes.txt"}}),
            "plan.source.file must also be listed in sources",
            id="unlisted-file",
        ),
        pytest.param(
            _refusal({"steps": [{**_STEP, "source": {"file": "notes.txt"}}]}),
            "plan.steps[0].source names a file, so that file must be in sources.",
            id="step-source-without-sources",
        ),
        pytest.param(
            _refusal({"source": {"url": "https://example.invalid/"}}),
            "plan.source.url must be a URL copied exactly from the user's message.",
            id="url",
        ),
        pytest.param(
            _refusal({"source": {"url": 7}}), "plan.source.url must be a URL", id="url-type"
        ),
        pytest.param(_refusal(sources={}), "sources must be a list of 1 to 32", id="sources"),
        pytest.param(_refusal(sources=[{"path": "a"}]), "sources[0] must have exactly", id="keys"),
        pytest.param(
            _refusal(sources=[{"path": "a\n", "excerpt": "x"}]),
            "sources[0].path must be a file path without control characters.",
            id="path",
        ),
        pytest.param(
            _refusal(sources=[{"path": "notes.txt", "excerpt": " "}]),
            "sources[0].excerpt must be nonempty text",
            id="excerpt",
        ),
        pytest.param(
            _refusal(sources=[{"path": "missing.txt", "excerpt": "x"}]),
            "sources[0].path does not exist in the session folder.",
            id="missing",
        ),
        pytest.param(
            _refusal(sources=[{"path": "notes.txt", "excerpt": "absent"}]),
            "sources[0].excerpt must be copied exactly from the file and appear there once.",
            id="unmatched",
        ),
        pytest.param(
            _refusal(
                sources=[
                    {"path": "notes.txt", "excerpt": "beta"},
                    {"path": "notes.txt", "excerpt": "beta"},
                ]
            ),
            "sources[1] repeats an earlier excerpt of the same file.",
            id="repeat",
        ),
        pytest.param(
            _refusal(sources=[{"path": ".", "excerpt": "x"}]),
            "sources[0].path is a folder.",
            id="session-folder",
        ),
        pytest.param(
            _refusal(sources=[{"path": "binary.dat", "excerpt": "x"}]),
            "sources[0].path is not UTF-8 text.",
            id="binary",
        ),
        pytest.param(
            _filed([{**_STEP, "source": {"url": "x"}}]),
            'plan.steps[0].source must be {"file": "<path listed in sources>"}.',
            id="step-source",
        ),
        pytest.param(
            _filed([{**_STEP, "source": {"file": "other.txt"}}]),
            "plan.steps[0].source.file must also be listed in sources.",
            id="step-unlisted",
        ),
        pytest.param(
            _filed([{**_STEP, "quote": "beta", "fragment": "L1"}]),
            "plan.steps[0].fragment is only for URL sources.",
            id="file-fragment",
        ),
        pytest.param(
            _filed(
                [{**_STEP, "source": {"file": "other.txt"}}],
                sources=[
                    {"path": "notes.txt", "excerpt": "alpha beta alpha"},
                    {"path": "other.txt", "excerpt": "other"},
                ],
            ),
            "plan.steps[0] names its own source file, so it needs a quote from it.",
            id="own-file-quote",
        ),
        pytest.param(
            _filed([{**_STEP, "quote": "gamma"}]),
            "plan.steps[0].quote must appear in exactly one excerpt",
            id="file-quote",
        ),
        pytest.param(
            _filed([{**_STEP, "quote": "alpha"}]),
            "plan.steps[0].quote must appear only once in its excerpt.",
            id="file-quote-twice",
        ),
        pytest.param(
            _filed([{**_STEP, "quote": "beta", "title": "One"}]),
            "plan.steps[0] has unsupported title.",
            id="file-extra",
        ),
    ],
)
def test_each_refused_plan_names_its_problem(case, payload, expected):
    ledger, _, folder = case
    (folder / "notes.txt").write_text("alpha beta alpha")
    (folder / "other.txt").write_text("other")
    (folder / "binary.dat").write_bytes(b"\xff\xfe")
    delivery, _ = _turn(case, text=_FOLDERS)
    detail = _error("invalid_plan", _apply, case, delivery, "start_guide", payload)
    assert detail.startswith(expected)
    assert len(detail) <= 512 and str(folder) not in detail


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"fallback": "\ud800"}, "plan.fallback must be valid Unicode text."),
        ({"kind": "proposal"}, 'plan.kind must be "start".'),
        ({"mode": "tour"}, 'plan.mode must be "walkthrough" or "drill".'),
    ],
)
def test_validator_names_fields_the_tool_checks_earlier(fields, expected):
    with pytest.raises(PlanError) as refused:
        validate_plan(
            {**_folder_walkthrough()["plan"], **fields}, request={}, guide_endpoint_id="agent"
        )
    assert str(refused.value) == expected


@pytest.mark.parametrize(
    ("fragment", "expected"),
    [
        ("L1 to L2", "plan.steps[0].fragment must be a URL fragment without the #"),
        ("L" * 256, "plan.steps[0].fragment makes the source URL too long."),
    ],
)
def test_url_fragment_refusals_name_the_step(case, fragment, expected):
    url = "https://example.invalid/" + "a" * 1900
    delivery, _ = _turn(case, text=f"Walk me through {url} please.")
    step = {"stepId": "one", "text": "Read it.", "quote": "Intro", "fragment": fragment}
    payload = _folder_walkthrough(source={"url": url}, steps=[step])
    detail = _error("invalid_plan", _apply, case, delivery, "start_guide", payload)
    assert detail.startswith(expected)
