"""Exercise agent-session negotiation and ledger visibility through the local HTTP service."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from test_kernel import Client, error, history, post

from macpd.api import bootstrap_workspace, start_service
from macpd.ledger import views

_CONTRACTS = Path(__file__).resolve().parents[2] / "contracts/v3/schemas"
_SESSION = "ses_" + "1" * 32
_AT = "2026-12-04T16:40:00.000Z"
_FUTURE = "2099-12-04T16:48:00.000Z"
_OFFER = {
    "supported": [{"major": 3, "minMinor": 0, "maxMinor": 1}],
    "capabilities": ["events", "agent-sessions", "unknown"],
}


@pytest.fixture
def workspace():
    # Prefer TMPDIR if AF_UNIX can bind there. Highly nested test roots use tempfile's default
    # short system fallback when available, or Service's normal long-path fallback.
    default = Path(tempfile.gettempdir())
    local = Path(__file__).resolve().parents[2] / ".pytest_cache" / "runtime" / "tmp"
    root = next(
        (
            base
            for base in (default, local)
            if base.is_dir() and len(os.fsencode(base / "r-xxxxxxxx" / "macpd.sock")) <= 103
        ),
        default,
    )
    with tempfile.TemporaryDirectory(prefix="r-", dir=root) as path:
        yield bootstrap_workspace(path)


def _valid(name, payload):
    schema = json.loads((_CONTRACTS / f"{name}.json").read_bytes())
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def _get(client, path):
    status, result = client.call("GET", path)
    assert status == 200, result
    return result


def _seed(service, workspace, message_id):
    """Store representative records without introducing a write route."""
    store = service._store
    with store.condition, store.write():
        store.run(
            """INSERT INTO sessions(id, connector, adapter, kind, endpoint, conversation,
                                    name, folder, profile, permissions, state, state_at, created, owner)
               VALUES (?, 'macp.test', 'acp', 'managed', ?, ?, 'Test agent', '/private/session',
                       'neutral', 'ask', 'working', ?, ?, ?)""",
            _SESSION,
            workspace.agents[0].endpoint_id,
            workspace.room_id,
            _AT,
            _AT,
            workspace.human.endpoint_id,
        )
        request = store.row(
            "SELECT id, recipient FROM request_details WHERE message = ?", message_id
        )
        member = store.member(request["recipient"], workspace.room_id)
        store.run(
            """INSERT INTO deliveries(id, session, kind, state, created, expires, started, route_ref)
               VALUES ('delivery', ?, 'request', 'read', ?, ?, ?, '/private/spool')""",
            _SESSION,
            _AT,
            _FUTURE,
            _AT,
        )
        store.run("UPDATE sessions SET active_delivery = 'delivery' WHERE id = ?", _SESSION)
        store.run(
            """UPDATE deliveries SET usage = ?, usage_source = 'native', usage_scope = 'turn'
               WHERE id = 'delivery'""",
            json.dumps({"inputTokens": 2, "costUsd": 0.02}),
        )
        store.run(
            """INSERT INTO delivery_items(delivery, ordinal, request, message, recipient_epoch,
                                          message_revision)
               VALUES ('delivery', 1, ?, ?, ?, 1)""",
            request["id"],
            message_id,
            member["epoch"],
        )
        store.run(
            """INSERT INTO delivery_facts(delivery, ordinal, fact, at, attester, detail)
               VALUES ('delivery', 0, 'delivered', ?, 'acp', 'private raw detail'),
                      ('delivery', 1, 'read', ?, 'acp', 'private raw detail')""",
            _AT,
            _AT,
        )
        card = {
            "id": "permission",
            "sessionId": _SESSION,
            "deliveryId": "delivery",
            "conversationId": workspace.room_id,
            "toolCallId": "permission",
            "tool": "Shell",
            "summary": "Check worktree",
            "state": "pending",
            "createdAt": _AT,
            "expiresAt": _FUTURE,
            "action": {"kind": "command", "ignored": "PRIVATE"},
            "detail": {"command": "git status", "cwd": "/private/session", "ignored": "PRIVATE"},
            "toolInput": {"secret": "PRIVATE"},
            "suggestedRule": {
                "kind": "command",
                "command": "git status",
                "cwd": "/private/session",
            },
        }
        for seq, state in ((1, "pending"), (104, "denied")):
            store.run(
                """INSERT INTO turn_events(delivery, seq, at, kind, payload)
                   VALUES ('delivery', ?, ?, 'permission', ?)""",
                seq,
                _AT,
                json.dumps({**card, "state": state}),
            )
        store.run(
            """INSERT INTO turn_events(delivery, seq, at, kind, payload)
               VALUES ('delivery', 2, ?, 'activity', ?)""",
            _AT,
            json.dumps(
                {
                    "id": "tool",
                    "kind": "command",
                    "title": "Run PRIVATE from /private/session",
                    "status": "completed",
                    "origin": "external",
                    "detail": {"command": "git status\n\t--short"},
                    "verifiedEffect": {"summary": "PRIVATE path was written"},
                    "secret": "PRIVATE",
                }
            ),
        )
        for seq in range(3, 104):
            store.run(
                """INSERT INTO turn_events(delivery, seq, at, kind, payload)
                   VALUES ('delivery', ?, ?, 'text', ?)""",
                seq,
                _AT,
                json.dumps({"block": str(seq), "ignored": "PRIVATE"}),
            )
        suggestion = json.dumps(
            {"kind": "command", "command": "git status", "cwd": "/private/session"}
        )
        action = json.dumps(
            {
                "action": {"kind": "command", "ignored": "PRIVATE"},
                "detail": {
                    "command": "git status",
                    "cwd": "/private/session",
                    "ignored": "PRIVATE",
                },
            }
        )
        old_offset = (
            (datetime.now(timezone.utc) - timedelta(hours=2))
            .astimezone(timezone(timedelta(hours=14)))
            .isoformat()
        )
        for key, expires in (
            ("permission", _FUTURE),
            ("expired", _AT),
            ("expired-offset", old_offset),
        ):
            store.run(
                """INSERT INTO permission_requests(
                       id, session, delivery, tool_call, tool, input, summary, state,
                       created, expires, suggested_rule)
                   VALUES (?, ?, 'delivery', ?, 'Shell', ?, 'Check worktree', 'pending', ?, ?, ?)""",
                key,
                _SESSION,
                key,
                action,
                _AT,
                expires,
                suggestion,
            )
        store.run(
            """INSERT INTO permission_rules(id, session, tool, match, created, from_request)
               VALUES ('rule', ?, 'Shell', ?, ?, 'permission')""",
            _SESSION,
            suggestion,
            _AT,
        )


def test_version_negotiation_gates_reads_and_preserves_legacy(workspace):
    with (
        start_service(workspace) as service,
        closing(Client(service.socket_path, workspace.human.token)) as client,
    ):
        error(client.call("GET", "/v3/sessions"), 401, "unauthorized")
        unsupported = [{"major": 3, "minMinor": 1, "maxMinor": 1}]
        detail = error(
            client.call(
                "POST", "/v3/sessions", dict(supported=unsupported, capabilities=["events"])
            ),
            426,
            "incompatible_version",
        )
        assert detail["supported"] == [{"major": 3, "minMinor": 0, "maxMinor": 0}]
        for offer in (
            {**_OFFER, "capabilities": ["events"]},
            {**_OFFER, "supported": [{"major": 3, "minMinor": 0, "maxMinor": 0}]},
        ):
            handshake = client.negotiate(offer)
            _valid("session-response", handshake)
            assert handshake["version"] == {"major": 3, "minor": 0}
            assert handshake["capabilities"] == ["events"]
            assert _get(client, history(workspace))["messages"] == []
            for route in (
                "/v3/sessions",
                f"/v3/sessions/{_SESSION}",
                f"/v3/sessions/{_SESSION}/rules",
                "/v3/messages/m/deliveries",
                "/v3/deliveries/d/activity?after=0",
                "/v3/permission-requests?state=pending",
            ):
                error(client.call("GET", route), 409, "unsupported_capability")
        handshake = client.negotiate({**_OFFER, "supported": unsupported})
        _valid("session-response", handshake)
        assert handshake["version"] == {"major": 3, "minor": 1}
        assert handshake["capabilities"] == ["agent-sessions", "events"]
        assert _get(client, "/v3/sessions") == {"sessions": []}


def test_ledger_views_check_actor_entitlement_and_redact_payloads(workspace):
    with start_service(workspace) as service, ExitStack() as stack:
        owner, recipient, peer = [
            stack.enter_context(closing(Client(service.socket_path, endpoint.token)))
            for endpoint in (workspace.human, *workspace.agents)
        ]
        store = service._store
        with store.condition, store.write():
            store.run(
                "UPDATE endpoints SET trust = 'owner', attested_by = '' WHERE id = ?",
                workspace.agents[1].endpoint_id,
            )
        for client in (owner, recipient, peer):
            client.negotiate(_OFFER)
        status, accepted = owner.call("POST", "/v3/messages", post(workspace))
        assert status == 201
        message_id = accepted["messageId"]
        _seed(service, workspace, message_id)
        deliveries = f"/v3/messages/{message_id}/deliveries"
        activity = "/v3/deliveries/delivery/activity"
        detail = f"/v3/sessions/{_SESSION}"
        rules = detail + "/rules"
        requests = "/v3/permission-requests?state=pending"

        session = _get(owner, detail)
        _valid("session", session)
        assert _get(owner, "/v3/sessions") == {"sessions": [session]}
        assert session["current"] == {"deliveryId": "delivery", "startedAt": _AT}
        assert session["open"] == [
            {"deliveryId": "delivery", "messageId": message_id, "state": "read"}
        ]
        assert session["ruleCount"] == 1
        usage = session["usage"]
        assert usage == {
            "figures": {
                "inputTokens": 2,
                "outputTokens": None,
                "cacheReadTokens": None,
                "cacheWriteTokens": None,
                "contextTokens": None,
                "costUsd": 0.02,
            },
            "source": "native",
            "scope": "turn",
        }
        _valid(
            "turn-event", dict(deliveryId="delivery", seq=104, at=_AT, kind="usage", usage=usage)
        )
        assert session["capabilities"] == {"v": 1, "values": {}, "assumed": [], "failed": []}

        with store.condition, store.write():
            store.run(
                """UPDATE sessions SET tool_version = 'tool-build', driver_version = 'driver-build',
                       check_passed = 1, declared_capabilities = ? WHERE id = ?""",
                json.dumps(
                    {
                        "turn.stop": True,
                        "turn.events": ["text", "future"],
                        "profile.choice": ["neutral"],
                        "future.grant": True,
                    }
                ),
                _SESSION,
            )
            for key, driver, result, reason in (
                ("turn.stop", "driver-build", "failed", "stream-invalid"),
                ("turn.events", "driver-build", "proven", None),
                ("profile.choice", "old-driver", "failed", "unsupported"),
            ):
                store.run(
                    """INSERT INTO capability_proofs(
                           connector, adapter, tool_version, driver_version, capability,
                           result, source, at, detail)
                       VALUES ('macp.test', 'acp', 'tool-build', ?, ?, ?, 'first-use', ?, ?)""",
                    driver,
                    key,
                    result,
                    _AT,
                    reason,
                )
        resolved = _get(owner, detail)
        _valid("session", resolved)
        assert resolved["capabilities"] == {
            "v": 1,
            "values": {"profile.choice": ["neutral"], "turn.events": ["text"]},
            "assumed": ["profile.choice"],
            "failed": [{"key": "turn.stop", "reason": "stream-invalid"}],
        }

        (permission,) = _get(owner, requests)["requests"]
        _valid("permission-request", permission)
        assert permission["id"] == "permission"
        assert permission["detail"] == {"command": "git status", "cwd": "/private/session"}
        (remembered,) = _get(owner, rules)["rules"]
        assert remembered["match"] == permission["suggestedRule"]

        expected = _get(owner, deliveries)
        _valid("delivery-page", expected)
        assert _get(recipient, deliveries) == expected
        assert expected["deliveries"] == [
            {
                "id": "delivery",
                "sessionId": _SESSION,
                "recipientEndpointId": workspace.agents[0].endpoint_id,
                "attempt": 1,
                "state": "read",
                "facts": [
                    {"ordinal": 0, "fact": "delivered", "at": _AT, "attester": "acp"},
                    {"ordinal": 1, "fact": "read", "at": _AT, "attester": "acp"},
                ],
            }
        ]
        assert _get(peer, f"/v3/messages/{message_id}")["messageId"] == message_id
        for client in (recipient, peer):
            assert _get(client, requests) == {"requests": []}
            assert _get(client, "/v3/sessions") == {"sessions": []}
            for route in (detail, rules):
                error(client.call("GET", route), 404, "not_found")
        for route in (deliveries, activity + "?after=0"):
            error(peer.call("GET", route), 404, "not_found")
        for route in (
            activity + "?after=-1",
            activity + "?after=1&after=2",
            "/v3/permission-requests?state=allowed",
        ):
            error(owner.call("GET", route), 400, "invalid_request")

        first = _get(recipient, activity + "?after=0")
        assert _get(recipient, activity) == first
        assert [event["seq"] for event in first["events"]] == list(range(2, 102))
        assert first["done"] is False
        for event in first["events"]:
            _valid("turn-event", event)
        assert "PRIVATE" not in json.dumps(first)
        assert "permission" not in {event["kind"] for event in first["events"]}
        tool_activity = {
            "id": "tool",
            "kind": "command",
            "title": "Command",
            "status": "completed",
            "origin": "external",
            "verifiedEffect": {"summary": "The service verified a side effect."},
        }
        assert first["events"][0]["activity"] == tool_activity
        owned = _get(owner, activity + "?after=0")
        assert [event["seq"] for event in owned["events"]] == list(range(1, 101))
        for event in owned["events"]:
            _valid("turn-event", event)
        assert "PRIVATE" not in json.dumps(owned)
        assert owned["events"][0]["permission"] == {**permission, "state": "pending"}
        assert owned["events"][1]["activity"] == {**tool_activity, "title": "git status --short"}
        store = service._store
        with store.condition, store.write():
            store.run(
                "UPDATE deliveries SET state = 'failed', failure = 'no-reply' WHERE id = 'delivery'"
            )
        assert _get(owner, activity + "?after=0")["done"] is False
        final = _get(recipient, activity + "?after=101")
        assert [event["seq"] for event in final["events"]] == [102, 103]
        assert final["done"] is True
        owned = _get(owner, activity + "?after=101")
        assert [event["seq"] for event in owned["events"]] == [102, 103, 104]
        assert owned["events"][-1]["permission"] == {**permission, "state": "denied"}
        assert _get(owner, activity + "?after=104") == {"events": [], "done": True}
        service.set_membership(workspace.agents[0].endpoint_id, workspace.room_id, active=False)
        for route in (deliveries, activity):
            error(recipient.call("GET", route), 404, "not_found")
        assert _get(owner, deliveries)["deliveries"][0]["failure"] == "no-reply"

        with store.condition, store.write():
            store.run(
                "UPDATE membership SET active = 0 WHERE endpoint = ? AND conversation = ?",
                workspace.human.endpoint_id,
                workspace.room_id,
            )
        assert _get(owner, requests) == {"requests": []}
        assert _get(owner, "/v3/sessions") == {"sessions": []}
        for route in (detail, rules, deliveries, activity):
            error(owner.call("GET", route), 404, "not_found")


def test_command_title_is_one_redacted_bounded_line():
    token = "A" * 43
    assert views._command_title("git status\n\t--short\x00\x9b end ") == "git status --short end"
    assert views._command_title(f"curl -H {token} x") == "curl -H [redacted] x"
    long = views._command_title("x" * 200)
    assert long == "x" * 120 + "…"


@pytest.mark.parametrize(
    "change",
    [
        {"id": "bad id"},
        {"sessionId": "session"},
        {"toolCallId": None},
        {"state": "unknown"},
        {"summary": ""},
        {"expiresAt": 3},
    ],
)
def test_malformed_permission_event_is_not_served(change):
    card = {
        "id": "permission",
        "sessionId": _SESSION,
        "deliveryId": "delivery",
        "conversationId": "room",
        "toolCallId": "call",
        "tool": "Shell",
        "summary": "Check worktree",
        "state": "denied",
        "createdAt": _AT,
        "expiresAt": _FUTURE,
        "action": {"kind": "edit"},
        "detail": {"path": "/one"},
        "suggestedRule": {"kind": "command", "command": "ls", "cwd": "/one"},
    }
    viewed = views._permission_view(card)
    assert viewed is not None and "suggestedRule" not in viewed
    assert views._permission_view({**card, **change}) is None
