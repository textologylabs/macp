"""Exercise file-backed nested guides over the private MCP subprocess."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import test_agentops_mcp as mcp

from macpd.agentops.handler import apply_to_store
from macpd.guides import guide_steps
from macpd.ledger import DeliveryItem, Ledger

daemon = mcp.daemon


def _read_turn(workspace, service, text="Walk me through the synthetic steps."):
    """A managed session with one read request delivery, as the manager leaves it."""
    store = service._store
    ledger = Ledger(store)
    endpoint = workspace.agents[0].endpoint_id
    human = store.authenticate(workspace.human.token)
    with store.condition:
        _, receipt = store.post(
            human,
            {
                "destination": {
                    "kind": "room",
                    "conversationId": workspace.room_id,
                    "topicId": workspace.topic_id,
                },
                "body": {"text": text},
                "intent": "ask",
                "mentions": [endpoint],
                "idempotencyKey": "nested-mcp-request",
            },
            frozenset({"guided-conversation"}),
        )
    message_id = receipt["messageId"]
    request_id = store.row("SELECT id FROM request_details WHERE message = ?", message_id)["id"]
    session = ledger.create_session(
        human,
        connector="macp.fake",
        adapter="fake",
        kind="managed",
        endpoint=endpoint,
        conversation=workspace.room_id,
        name=endpoint,
        folder=str(workspace.path),
        profile="neutral",
        permissions="ask",
        check_passed=True,
    )["id"]
    delivery = ledger.create_delivery(
        session,
        "request",
        [DeliveryItem(message_id, request_id)],
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        allowed_ops=("start_guide", "answer"),
    )["id"]
    ledger.advance_delivery(delivery, "queued", attester="manager")
    ledger.advance_delivery(delivery, "delivered", attester="manager")
    ledger.advance_session(session, "working", delivery_id=delivery)
    ledger.advance_delivery(delivery, "read", attester="manager")
    return human, message_id, session, delivery


@pytest.mark.parametrize("depth", [2, 3])
def test_private_mcp_stages_and_attaches_nested_file_guide(daemon, depth):
    workspace, service = daemon
    store = service._store
    human, message_id, session, delivery = _read_turn(workspace, service)
    first_excerpt = "Check the example output."
    other_excerpt = "Compare these records."
    (workspace.path / "guide.txt").write_text(first_excerpt, encoding="utf-8")
    (workspace.path / "other.txt").write_text(other_excerpt, encoding="utf-8")
    child = {
        "stepId": "child",
        "text": "Compare the records.",
        "quote": "records",
        "source": {"file": "other.txt"},
    }
    expected = [
        ("first", "guide.txt", first_excerpt, "example"),
        ("child", "other.txt", other_excerpt, "records"),
    ]
    if depth == 3:
        child["children"] = [{"stepId": "leaf", "text": "Confirm the output.", "quote": "output"}]
        expected.append(("leaf", "guide.txt", first_excerpt, "output"))
    guide = {
        "kind": "walkthrough",
        "plan": {
            "kind": "start",
            "mode": "walkthrough",
            "planId": "nested-guide",
            "revision": 1,
            "source": {"file": "guide.txt"},
            "fallback": first_excerpt,
            "steps": [
                {
                    "stepId": "first",
                    "text": first_excerpt,
                    "quote": "example",
                    "children": [child],
                }
            ],
        },
        "sources": [
            {"path": "guide.txt", "excerpt": first_excerpt},
            {"path": "other.txt", "excerpt": other_excerpt},
        ],
    }
    _, reply = mcp._child(service.agent_ops_server(session), mcp._tool(1, args=guide))
    assert reply["result"]["isError"] is False
    with store.condition:
        staged = store.row(
            "SELECT guide FROM agent_operation_receipts WHERE delivery = ? AND operation = ?",
            delivery,
            "start_guide",
        )
        staged_guide = json.loads(staged["guide"])["guided"]
        assert staged_guide["answersMessageId"] == message_id
        obligation = store.row("SELECT state FROM obligations WHERE message = ?", message_id)
        assert obligation["state"] == "pending"

    result = apply_to_store(
        store, session, delivery, "answer", {"text": "Guide ready."}, "", "manager"
    )
    answer_id = result["message_id"]
    assert answer_id is not None
    with store.condition:
        attached = store.present(human, store.message_row(human, answer_id))["body"]["guided"]
        assert attached == staged_guide
        steps = guide_steps(attached["steps"], mode="walkthrough")
        assert [step["stepId"] for step in steps] == [step_id for step_id, *_ in expected]
        for step, (_, path, excerpt, quote) in zip(steps, expected, strict=True):
            anchor = step["anchor"]
            source = anchor["source"]
            assert source["locator"] == f"file:{path}"
            assert anchor["quote"] == excerpt[anchor["start"] : anchor["end"]] == quote
            assert (
                store.external_preview(human, answer_id, source["sourceId"], source["revision"])[
                    "text"
                ]
                == excerpt
            )


def test_private_mcp_refusal_of_a_folder_source_says_what_to_send(daemon):
    workspace, service = daemon
    store = service._store
    _, _, session, delivery = _read_turn(
        workspace, service, "Walk me through the folders you created here, one step per folder."
    )
    (workspace.path / "alpha").mkdir()
    steps = [{"stepId": "alpha", "text": "Open the alpha folder."}]
    plan = {
        "kind": "start",
        "mode": "walkthrough",
        "planId": "folders",
        "revision": 1,
        "source": {"file": "alpha"},
        "fallback": "The alpha folder.",
        "steps": steps,
    }
    refused = {
        "kind": "walkthrough",
        "plan": plan,
        "sources": [{"path": str(workspace.path / "alpha"), "excerpt": "alpha/"}],
    }
    _, reply = mcp._child(service.agent_ops_server(session), mcp._tool(1, args=refused))
    assert reply["result"]["isError"] is True
    (content,) = reply["result"]["content"]
    assert content["text"].startswith("invalid_plan: sources[0].path is a folder.")
    assert str(workspace.path) not in content["text"]

    accepted = {"kind": "walkthrough", "plan": {**plan, "source": {"request": True}}}
    _, reply = mcp._child(service.agent_ops_server(session), mcp._tool(2, args=accepted))
    assert reply["result"]["isError"] is False
    with store.condition:
        assert store.row(
            "SELECT 1 FROM agent_operation_receipts WHERE delivery = ? AND operation = ?",
            delivery,
            "start_guide",
        )
