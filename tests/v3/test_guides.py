"""Native adapter guide negotiation, source binding and graceful fallback."""

from __future__ import annotations

import json
from contextlib import closing

from test_kernel import client, post, workspace

from macpd.api import start_service
from macpd.guides import NATIVE_GUIDE_MARKER, bind_native_sources, guide_prompt, parse_native_reply

_ = workspace  # Register the shared scratch workspace fixture with pytest.
_URL = "https://example.org/install?product=preview"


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
        plan["steps"][0].update(quote="save_cursor(position)", fragment="L12")
        plan["steps"][1].update(quote="sleep(backoff)", fragment="L34")
        result = parse_native_reply(_raw(plan), request=request, guide_endpoint_id=guide)
        assert len(result.sources) == 3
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

        first = result.body["guided"]["steps"][0]
        followup = {
            **original,
            "idempotencyKey": "native-guide-step-before-revoke",
            "replyTo": receipt["messageId"],
            "body": {"text": "What happens if the cursor write fails?"},
            "stepContext": {
                "planId": "scratch-guide",
                "revision": 1,
                "stepId": first["stepId"],
                "passage": first["text"],
            },
        }
        code, asked = human.call("POST", "/v3/messages", followup)
        assert code == 201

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


def test_offer_remains_an_offer_with_no_fabricated_answer_id():
    plan = _plan(kind="offer")
    notice = _request(f"I use {_URL}", intent="send")
    result = parse_native_reply(_raw(plan), request=notice, guide_endpoint_id="guide")
    assert result.body["guided"]["kind"] == "offer"
    assert "answersMessageId" not in result.body["guided"]
