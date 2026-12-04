"""Native adapter guide negotiation, source binding and graceful fallback."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from test_kernel import client, error, post

from macpd.api import bootstrap_workspace, start_service
from macpd.guides import NATIVE_GUIDE_MARKER, bind_native_sources, guide_prompt, parse_native_reply

_URL = "https://example.org/install?product=preview"


@pytest.fixture
def workspace():
    # Keep the database and short AF_UNIX socket path inside this checkout.
    checkout = Path(__file__).resolve().parents[2]
    with TemporaryDirectory(prefix=".g-", dir=checkout) as root:
        yield bootstrap_workspace(root)


def _plan(mode="walkthrough", kind="start", source=None):
    result = {
        "kind": kind,
        "mode": mode,
        "planId": "scratch-guide",
        "revision": 1,
        "fallback": "Download the package.\nVerify the displayed version.",
        "source": source or {"url": _URL},
        "steps": [
            {"stepId": "install", "text": "Download the package."},
            {"stepId": "verify", "text": "Verify the displayed version."},
        ],
    }
    return result


def _raw(plan):
    return NATIVE_GUIDE_MARKER + "\n" + json.dumps(plan)


def _request(text, **changes):
    return {
        "messageId": "request-1",
        "revision": 1,
        "intent": "ask",
        "destination": {"kind": "room", "conversationId": "room", "topicId": "topic"},
        "mentions": ["guide"],
        "body": {"text": text},
        **changes,
    }


def test_native_walkthrough_binds_the_authored_guide_and_only_the_requested_url():
    request = _request(f"Walk me through [this guide]({_URL}).")
    result = parse_native_reply(_raw(_plan()), request=request, guide_endpoint_id="guide")
    assert result.body["guided"] == {
        "kind": "start",
        "mode": "walkthrough",
        "planId": "scratch-guide",
        "revision": 1,
        "source": {
            "kind": "external",
            "sourceId": result.sources[0].source_id,
            "revision": result.sources[0].revision,
            "locator": _URL,
        },
        "steps": _plan()["steps"],
        "answersMessageId": request["messageId"],
        "guideEndpointId": "guide",
    }
    assert [item.text for item in result.sources] == [_URL]
    assert NATIVE_GUIDE_MARKER in guide_prompt(request, "guide")
    assert not guide_prompt(request, "other")
    assert not guide_prompt(request, "guide", enabled=False)

    # A + and punctuation inside a URL survive markdown delimiters.
    marked_url = "https://example.org/Preview_(beta)?folder=c%2B%2B"
    marked = parse_native_reply(
        _raw(_plan(source={"url": marked_url})),
        request=_request(f"Walk me through [these steps]({marked_url})."),
        guide_endpoint_id="guide",
    )
    assert marked.body["guided"]["source"]["locator"] == marked_url

    for variant in (
        _plan(source={"url": "https://example.org/install"}),
        _plan(source={"url": "https://different.example.org/install"}),
        _plan(source={"request": True}),
        {**_plan(), "guideEndpointId": "other"},
        {**_plan(), "revision": True},
        {**_plan(), "steps": [_plan()["steps"][0]] * 2},
    ):
        rejected = parse_native_reply(_raw(variant), request=request, guide_endpoint_id="guide")
        assert rejected.body == {"text": _plan()["fallback"]}
        assert not rejected.sources
    for params in ({"enabled": False}, {"guide_endpoint_id": "other"}):
        rejected = parse_native_reply(
            _raw(_plan()), request=request, **{"guide_endpoint_id": "guide", **params}
        )
        assert rejected.body == {"text": _plan()["fallback"]}


def test_exact_quoted_passages_and_plain_inaccessible_replies():
    request = _request("Review this diff.\n🐈 wait(1)\nRollback is disabled.")
    plan = _plan("drill", source={"request": True})
    plan["steps"][0]["quote"] = "wait(1)"
    plan["steps"][1]["quote"] = "Rollback is disabled."
    result = parse_native_reply(_raw(plan), request=request, guide_endpoint_id="guide")
    first, second = result.body["guided"]["steps"]
    assert first["anchor"] == {
        "source": result.body["guided"]["source"],
        "start": 20,
        "end": 27,
        "quote": "wait(1)",
    }
    assert second["anchor"]["quote"] == "Rollback is disabled."
    assert not result.sources

    for invalid in (
        {**plan, "steps": plan["steps"][:1]},
        {**plan, "steps": [{**plan["steps"][0], "quote": "the client guessed"}, plan["steps"][1]]},
    ):
        reply = parse_native_reply(_raw(invalid), request=request, guide_endpoint_id="guide")
        assert reply.body == {"text": plan["fallback"]}

    unavailable = "I could not read the private diff. Please paste the relevant section."
    context = {
        "planId": "scratch-guide",
        "revision": 1,
        "stepId": "install",
        "passage": "Download.",
    }
    request["stepContext"] = context
    assert not guide_prompt(request, "guide")
    assert parse_native_reply(unavailable, request=request, guide_endpoint_id="guide").body == {
        "text": unavailable
    }
    assert (
        parse_native_reply(_raw(plan), request=request, guide_endpoint_id="guide").step_context
        == context
    )


def _step(step_id, **fields):
    return {"stepId": step_id, "text": step_id, **fields}


@pytest.mark.parametrize("depth", [2, 3])
def test_native_walkthrough_preserves_nested_order_across_revisions(depth):
    children = [_step("verify-version"), _step("verify-signature")]
    if depth == 3:
        children[0]["children"] = [_step("open-settings"), _step("find-version")]
    steps = [_step("install", children=children), _step("restart")]
    plan = {**_plan(), "steps": steps}
    request = _request(f"Walk me through {_URL}")
    first = parse_native_reply(_raw(plan), request=request, guide_endpoint_id="guide")
    assert first.body["guided"]["steps"] == steps

    reordered = [steps[1], {**steps[0], "children": children[::-1]}]
    revised = parse_native_reply(
        _raw({**plan, "revision": 2, "steps": reordered}),
        request=request,
        guide_endpoint_id="guide",
    )
    assert revised.body["guided"] == {
        **first.body["guided"],
        "revision": 2,
        "steps": reordered,
    }


def _step_tree():
    # Eight lists of 31 children plus their eight parents make 256 steps.
    return [
        _step(f"root-{root}", children=[_step(f"leaf-{root}-{leaf}") for leaf in range(31)])
        for root in range(8)
    ]


@pytest.mark.parametrize(
    "steps",
    [
        [_step("root", children=[_step(f"leaf-{index}") for index in range(32)])],
        _step_tree(),
    ],
    ids=["32-siblings", "256-steps"],
)
def test_native_walkthrough_accepts_step_limits(steps):
    plan = {**_plan(), "steps": steps}
    result = parse_native_reply(
        _raw(plan), request=_request(f"Walk me through {_URL}"), guide_endpoint_id="guide"
    )
    assert result.body["guided"]["steps"] == steps


@pytest.mark.parametrize(
    "steps",
    [
        [
            _step(
                "root",
                children=[_step("sub", children=[_step("third", children=[_step("fourth")])])],
            )
        ],
        [_step("root", children=[_step(f"leaf-{index}") for index in range(33)])],
        [*_step_tree(), _step("one-more")],
        [_step("root", children=[])],
        [_step("first", children=[_step("same")]), _step("second", children=[_step("same")])],
    ],
    ids=["4-levels", "33-siblings", "257-steps", "empty-children", "cross-branch-duplicate"],
)
def test_native_walkthrough_uses_plain_fallback_for_invalid_trees(steps):
    plan = {**_plan(), "steps": steps}
    result = parse_native_reply(
        _raw(plan), request=_request(f"Walk me through {_URL}"), guide_endpoint_id="guide"
    )
    assert result.body == {"text": plan["fallback"]}
    assert not result.sources


def test_native_drill_child_gets_its_own_anchor_and_requires_one():
    request = _request("Review this diff. 🐈 Parent quote / Child quote / Other quote")
    plan = _plan("drill", source={"request": True})
    child = _step("child", quote="Child quote")
    plan["steps"][0].update(quote="Parent quote", children=[child])
    plan["steps"][1].update(quote="Other quote")
    result = parse_native_reply(_raw(plan), request=request, guide_endpoint_id="guide")
    guided = result.body["guided"]
    parent = guided["steps"][0]
    assert parent["children"] == [
        _step(
            "child",
            anchor={"source": guided["source"], "start": 35, "end": 46, "quote": "Child quote"},
        )
    ]
    assert parent["anchor"]["quote"] == "Parent quote"

    del child["quote"]
    rejected = parse_native_reply(_raw(plan), request=request, guide_endpoint_id="guide")
    assert rejected.body == {"text": plan["fallback"]}
    assert not rejected.sources


def test_native_flat_walkthrough_body_encoding_is_stable():
    request = _request("Walk me through these steps.")
    result = parse_native_reply(
        _raw(_plan(source={"request": True})), request=request, guide_endpoint_id="guide"
    )
    assert json.dumps(result.body, separators=(",", ":")).encode() == (
        b'{"text":"Download the package.\\nVerify the displayed version.","guided":'
        b'{"kind":"start","mode":"walkthrough","guideEndpointId":"guide","planId":"scratch-guide",'
        b'"revision":1,"source":{"kind":"message","messageId":"request-1","revision":1},'
        b'"steps":[{"stepId":"install","text":"Download the package."},'
        b'{"stepId":"verify","text":"Verify the displayed version."}],"answersMessageId":"request-1"}}'
    )


def test_real_kernel_accepts_and_replays_a_native_external_review_once(workspace):
    with (
        start_service(workspace) as service,
        closing(client(service, workspace.human)) as human,
        closing(client(service, workspace.agents[0])) as agent,
    ):
        human.negotiate()
        agent.negotiate()
        original = post(workspace)
        original["body"]["text"] = f"Review this merge request {_URL}"
        code, request = human.call("POST", "/v3/messages", original)
        assert code == 201
        request = {**original, **request}
        guide = workspace.agents[0].endpoint_id
        plan = _plan("drill")
        plan["steps"][0].update(
            quote="save_cursor(position)",
            fragment="L12",
            children=[
                {
                    "stepId": "failed-write",
                    "text": "Keep the cursor unchanged if the write fails.",
                    "quote": "write_record(record)",
                    "fragment": "L13",
                }
            ],
        )
        plan["steps"][1].update(quote="sleep(backoff)", fragment="L34")
        result = parse_native_reply(_raw(plan), request=request, guide_endpoint_id=guide)
        assert len(result.sources) == 4
        assert result.body["guided"]["steps"][0]["anchor"]["source"]["locator"] == _URL + "#L12"
        bind_native_sources(service, workspace.topic_id, result.sources)
        bind_native_sources(service, workspace.topic_id, result.sources)

        payload = {
            "destination": original["destination"],
            "replyTo": request["messageId"],
            "intent": "send",
            "mentions": [],
            "idempotencyKey": "native-guide-reply",
            "body": result.body,
        }
        code, receipt = agent.call("POST", "/v3/messages", payload)
        assert code == 201
        assert agent.call("POST", "/v3/messages", payload) == (200, receipt)
        code, message = human.call("GET", f"/v3/messages/{receipt['messageId']}")
        assert code == 200
        assert message["body"] == result.body

        child = result.body["guided"]["steps"][0]["children"][0]
        child_source = child["anchor"]["source"]
        assert child_source["locator"] == _URL + "#L13"
        preview = (
            f"/v3/messages/{receipt['messageId']}/source"
            f"?sourceId={child_source['sourceId']}&revision={child_source['revision']}"
        )
        assert human.call("GET", preview) == (
            200,
            {
                "sourceId": child_source["sourceId"],
                "revision": child_source["revision"],
                "text": "write_record(record)",
                "truncated": False,
            },
        )

        followup = {
            **original,
            "idempotencyKey": "native-guide-step-before-revoke",
            "replyTo": receipt["messageId"],
            "body": {"text": "What happens if the cursor write fails?"},
            "stepContext": {
                "planId": "scratch-guide",
                "revision": 1,
                "stepId": child["stepId"],
                "passage": child["text"],
            },
        }
        code, asked = human.call("POST", "/v3/messages", followup)
        assert code == 201

        code, context_message = human.call("GET", f"/v3/messages/{asked['messageId']}")
        assert code == 200
        assert context_message["stepContext"] == followup["stepContext"]

        source = result.body["guided"]["source"]
        service.revoke_source(workspace.topic_id, source["sourceId"], source["revision"])
        code, withheld = human.call("GET", f"/v3/messages/{receipt['messageId']}")
        assert code == 200
        assert withheld["body"] == {"text": result.body["text"]}
        code, _ = human.call("GET", f"/v3/messages/{asked['messageId']}")
        assert code == 404
        code, _ = human.call(
            "POST",
            "/v3/messages",
            {
                **followup,
                "idempotencyKey": "native-guide-step-after-revoke",
            },
        )
        assert code == 404
        code, _ = agent.call(
            "POST",
            "/v3/messages",
            {
                **payload,
                "body": {"text": "Retry the cursor write."},
                "idempotencyKey": "native-guide-late-reply",
                "replyTo": asked["messageId"],
            },
        )
        assert code == 404


def test_real_kernel_flat_offer_encoding_is_stable(workspace):
    with (
        start_service(workspace) as service,
        closing(client(service, workspace.human)) as human,
        closing(client(service, workspace.agents[0])) as agent,
    ):
        human.negotiate()
        agent.negotiate()
        original = post(workspace)
        original["body"]["text"] = "Review the release procedure."
        code, request = human.call("POST", "/v3/messages", original)
        assert code == 201
        request = {**original, **request}
        guide = workspace.agents[0].endpoint_id
        result = parse_native_reply(
            _raw(_plan(kind="offer", source={"request": True})),
            request=request,
            guide_endpoint_id=guide,
        )
        code, receipt = agent.call(
            "POST",
            "/v3/messages",
            {
                "destination": request["destination"],
                "intent": "send",
                "mentions": [],
                "idempotencyKey": "native-flat-guide",
                "body": result.body,
            },
        )
        assert code == 201
        with closing(sqlite3.connect(workspace.path / "messages.db")) as database:
            stored = database.execute(
                "SELECT payload FROM messages WHERE id = ?", (receipt["messageId"],)
            ).fetchone()[0]

    # Freeze the pre-nesting order and separators of the persisted message.
    destination = json.dumps(request["destination"], separators=(",", ":"))
    expected = (
        f'{{"destination":{destination},"intent":"send","mentions":[],"body":'
        r'{"text":"Download the package.\nVerify the displayed version.","guided":'
        f'{{"kind":"offer","mode":"walkthrough","guideEndpointId":"{guide}",'
        f'"planId":"scratch-guide","revision":1,"source":{{"kind":"message",'
        f'"messageId":"{request["messageId"]}","revision":1}},'
        '"steps":[{"stepId":"install","text":"Download the package."},'
        '{"stepId":"verify","text":"Verify the displayed version."}]}}'
        f',"messageId":"{receipt["messageId"]}","revision":1,'
        f'"topicPosition":{receipt["topicPosition"]},"committedAt":"{receipt["committedAt"]}",'
        f'"senderEndpointId":"{guide}"}}'
    )
    assert stored == expected.encode()


def test_real_kernel_validates_nested_anchors_and_uses_the_exact_nested_context(workspace):
    uri = "/v3/messages"
    with (
        start_service(workspace) as service,
        closing(client(service, workspace.human)) as human,
        closing(client(service, workspace.agents[0])) as agent,
    ):
        human.negotiate()
        agent.negotiate()
        original = post(workspace)
        original["body"]["text"] = f"Review the release procedure at {_URL}"
        code, receipt = human.call("POST", uri, original)
        assert code == 201
        request = {**original, **receipt}
        plan = _plan("drill")
        grandchild = _step("verify-note", quote="upload release notes", fragment="L24")
        child = _step(
            "verify-artifact", quote="publish artifact", fragment="L23", children=[grandchild]
        )
        plan["steps"][0].update(quote="assemble artifact", fragment="L22", children=[child])
        plan["steps"][1].update(quote="notify subscribers", fragment="L25")
        result = parse_native_reply(
            _raw(plan), request=request, guide_endpoint_id=workspace.agents[0].endpoint_id
        )
        bind_native_sources(service, workspace.topic_id, result.sources)
        leaf = result.body["guided"]["steps"][0]["children"][0]["children"][0]
        payload = {
            **post(workspace, key="nested-anchor", replyTo=request["messageId"]),
            "intent": "send",
            "mentions": [],
            "body": result.body,
        }
        anchor = leaf["anchor"]
        leaf["anchor"] = {**anchor, "quote": "Unverified excerpt."}
        error(agent.call("POST", uri, payload), 400, "invalid_request")
        leaf["anchor"] = anchor
        code, accepted = agent.call("POST", uri, payload)
        assert code == 201
        guide_url = f"{uri}/{accepted['messageId']}"
        assert human.call("GET", guide_url)[1]["body"] == result.body
        source = anchor["source"]
        preview = f"{guide_url}/source?sourceId={source['sourceId']}&revision={source['revision']}"
        assert human.call("GET", preview) == (
            200,
            {
                "sourceId": source["sourceId"],
                "revision": source["revision"],
                "text": "upload release notes",
                "truncated": False,
            },
        )

        context = {
            "planId": plan["planId"],
            "revision": plan["revision"],
            "stepId": leaf["stepId"],
            "passage": leaf["text"],
        }
        question = post(
            workspace, key="nested-context", replyTo=accepted["messageId"], stepContext=context
        )
        error(
            human.call(
                "POST", uri, {**question, "stepContext": {**context, "passage": child["text"]}}
            ),
            400,
            "invalid_request",
        )
        code, asked = human.call("POST", uri, question)
        assert code == 201
        answer = {
            **post(workspace, key="nested-answer", replyTo=asked["messageId"]),
            "intent": "send",
            "mentions": [],
            "body": {"text": "Upload them before publishing."},
        }
        code, answered = agent.call("POST", uri, answer)
        assert code == 201
        assert human.call("GET", f"{uri}/{answered['messageId']}")[1]["stepContext"] == context

        service.revoke_source(workspace.topic_id, source["sourceId"], source["revision"])
        code, withheld = human.call("GET", guide_url)
        assert code == 200
        assert withheld["body"] == {"text": result.body["text"]}
        error(human.call("GET", preview), 404, "not_found")
        error(human.call("GET", f"{uri}/{asked['messageId']}"), 404, "not_found")
        error(
            human.call("POST", uri, {**question, "idempotencyKey": "revoked-nested-context"}),
            404,
            "not_found",
        )


def test_offer_remains_an_offer_with_no_fabricated_answer_id():
    plan = _plan(kind="offer")
    notice = _request(f"I use {_URL}", intent="send")
    result = parse_native_reply(_raw(plan), request=notice, guide_endpoint_id="guide")
    assert result.body["guided"]["kind"] == "offer"
    assert "answersMessageId" not in result.body["guided"]
