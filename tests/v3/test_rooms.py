"""Exercise room authority and request semantics through the private socket."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing

import pytest
from test_kernel import Client, client, error, history, inbox, post
from test_kernel import workspace as workspace

from macpd.api import start_service


def coordination(workspace):
    return f"/v3/rooms/{workspace.room_id}/coordination"


def command(peer, workspace, action, *, version=1, key=None, **fields):
    return peer.call(
        "POST",
        f"/v3/rooms/{workspace.room_id}/actions",
        dict(action=action, expectedVersion=version, idempotencyKey=key or action, **fields),
    )


def send(peer, workspace, key, *, version=1, text="A useful fact", **fields):
    return peer.call(
        "POST",
        "/v3/messages",
        {
            **post(workspace, key=key, expectedVersion=version),
            "intent": "send",
            "mentions": [],
            "body": {"text": text},
            **fields,
        },
    )


def roster(snapshot, endpoint):
    return next(member for member in snapshot["members"] if member["endpointId"] == endpoint)


def consume(peer, workspace, request, epoch=1):
    return peer.call(
        "POST",
        f"/v3/rooms/{workspace.room_id}/actions",
        dict(action="consumeWake", requestId=request, epoch=epoch),
    )


def test_competing_transfers_and_audited_owner_recovery(workspace):
    first, second = workspace.agents
    with start_service(workspace) as service, ExitStack() as stack:
        human, other_human, agent, other_agent = [
            stack.enter_context(closing(client(service, endpoint)))
            for endpoint in (workspace.human, workspace.human, first, second)
        ]
        for peer in (human, other_human, agent, other_agent):
            peer.negotiate()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda pair: command(
                        pair[0],
                        workspace,
                        "transfer",
                        endpointId=pair[1].endpoint_id,
                        key=pair[1].endpoint_id,
                    ),
                    [(human, first), (other_human, second)],
                )
            )
        assert sorted(status for status, _ in results) == [200, 409]
        snapshot = next(payload for status, payload in results if status == 200)
        lead = snapshot["coordinatorEndpointId"]
        assert snapshot["roomVersion"] == 2 and snapshot["coordinatorTerm"] == 2
        assert [m["endpointId"] for m in snapshot["members"] if m["role"] == "coordinator"] == [
            lead
        ]
        error(command(human, workspace, "createTopic", version=2, name="Late"), 403, "forbidden")
        delayed = send(human, workspace, "late-post", version=1)
        assert error(delayed, 409, "stale_version")["currentVersion"] == 2
        lead_peer = agent if lead == first.endpoint_id else other_agent
        status, snapshot = command(lead_peer, workspace, "createTopic", version=2, name="Review")
        assert status == 200
        topic = snapshot["topics"][-1]
        assert topic["name"] == "Review"
        assert (
            lead_peer.call("GET", history(workspace).replace(workspace.topic_id, topic["topicId"]))[
                0
            ]
            == 200
        )
        error(command(lead_peer, workspace, "remove", version=3, endpointId=lead), 403, "forbidden")
        error(
            command(
                lead_peer,
                workspace,
                "recover",
                version=3,
                endpointId=first.endpoint_id,
                reason="Not authorised",
                confirmRoomId=workspace.room_id,
            ),
            403,
            "forbidden",
        )
        fields = dict(
            endpointId=workspace.human.endpoint_id,
            reason="Native session lost",
            confirmRoomId=workspace.room_id,
        )
        status, recovered = command(human, workspace, "recover", version=3, **fields)
        assert status == 200 and recovered["coordinatorTerm"] == 3
        assert command(human, workspace, "recover", version=3, **fields) == (200, recovered)
        status, changed = command(
            human, workspace, "renameTopic", version=4, topicId=topic["topicId"], name="Findings"
        )
        assert status == 200 and changed["topics"][-1] == {
            **topic,
            "name": "Findings",
            "revision": 2,
        }
        with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
            assert db.execute(
                "SELECT previous, replacement, reason FROM room_authority_audit WHERE term = 3"
            ).fetchone() == (lead, workspace.human.endpoint_id, fields["reason"])


def test_scoped_invite_remove_reinvite_preserves_direct_privacy(workspace):
    endpoint, conversation, topic = "native-agent", "native-direct", "native-topic"
    other_endpoint, other_conversation, other_topic = "other-agent", "other-direct", "other-topic"
    with start_service(workspace) as service, ExitStack() as stack:
        human = stack.enter_context(closing(client(service, workspace.human)))
        human.negotiate()
        token = service.ensure_direct_endpoint(endpoint, conversation, topic)
        service.ensure_direct_endpoint(other_endpoint, other_conversation, other_topic)
        service.add_consumer(endpoint, "native-consumer", scope=conversation)
        native = stack.enter_context(closing(Client(service.socket_path, token)))
        native.negotiate()
        direct = dict(kind="direct", conversationId=conversation, topicId=topic)
        direct_path = f"/v3/conversations/direct/{conversation}/topics/{topic}/messages"
        other_path = f"/v3/conversations/direct/{other_conversation}/topics/{other_topic}/messages"
        assert native.call("GET", direct_path)[0] == 200
        error(native.call("GET", other_path), 404, "not_found")
        error(native.call("GET", coordination(workspace)), 404, "not_found")
        assert send(human, workspace, "pre-invite")[0] == 201
        status, snapshot = command(
            human, workspace, "invite", endpointId=endpoint, brief="Review the log"
        )
        assert status == 200 and roster(snapshot, endpoint)["brief"] == "Review the log"
        assert native.call("GET", history(workspace))[1]["messages"] == []
        assert native.call("GET", coordination(workspace))[1]["roomVersion"] == 2
        legacy = {**post(workspace, key="no-version"), "intent": "send", "mentions": []}
        error(native.call("POST", "/v3/messages", legacy), 409, "stale_version")
        status, asked = send(
            human, workspace, "assigned", version=2, intent="ask", mentions=[endpoint]
        )
        assert status == 201
        mailbox = "/v3/inbox?consumerId=native-consumer&after=0"
        first_delivery = native.call("GET", mailbox)[1]["entries"][0]
        assert first_delivery["message"]["messageId"] == asked["messageId"]
        assert first_delivery["membershipEpoch"] == 1
        assert command(human, workspace, "remove", version=2, endpointId=endpoint)[0] == 200
        error(native.call("GET", f"/v3/messages/{asked['messageId']}"), 404, "not_found")
        assert native.call("GET", mailbox)[1]["entries"] == []
        assert native.call("GET", direct_path)[0] == 200
        status, returned = command(
            human,
            workspace,
            "invite",
            version=3,
            key="reinvite",
            endpointId=endpoint,
            brief="Resume with fresh context",
        )
        assert status == 200 and roster(returned, endpoint)["epoch"] == 2
        assert native.call("GET", history(workspace))[1]["messages"] == []
        assert native.call("GET", "/v3/requests")[1] == {"requests": []}
        assert returned["requests"][0]["recipientAvailable"] is False
        assert (
            send(human, workspace, "reassigned", version=4, intent="ask", mentions=[endpoint])[0]
            == 201
        )
        assert native.call("GET", mailbox)[1]["entries"][0]["membershipEpoch"] == 2
        private = {
            **post(workspace, key="private"),
            "destination": direct,
            "mentions": [],
            "intent": "send",
        }
        assert human.call("POST", "/v3/messages", private)[0] == 201
        error(native.call("GET", other_path), 404, "not_found")
        with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
            assert db.execute(
                "SELECT epoch, joined, left_at, brief FROM room_membership_epochs WHERE endpoint = ? ORDER BY epoch",
                (endpoint,),
            ).fetchall() == [(1, 2, 3, "Review the log"), (2, 3, None, "Resume with fresh context")]


def test_request_evidence_clarification_reply_redirect_decline_and_cancel(workspace):
    primary, secondary = workspace.agents
    with start_service(workspace) as service, ExitStack() as stack:
        human, agent, peer = [
            stack.enter_context(closing(client(service, endpoint)))
            for endpoint in (workspace.human, primary, secondary)
        ]
        for endpoint in (human, agent, peer):
            endpoint.negotiate()
        status, original = send(
            human,
            workspace,
            "original",
            intent="ask",
            mentions=[primary.endpoint_id, secondary.endpoint_id],
            dueAt="2000-01-01T00:00:00.000Z",
        )
        assert status == 201
        requests = human.call("GET", "/v3/requests")[1]["requests"]
        assert len(requests) == 2
        mine = agent.call("GET", "/v3/requests")[1]["requests"][0]["requestId"]
        theirs = peer.call("GET", "/v3/requests")[1]["requests"][0]["requestId"]
        original_id = original["messageId"]
        assert command(agent, workspace, "ack", requestId=mine)[0] == 200
        assert (
            command(agent, workspace, "progress", requestId=mine, reason="Reviewed two files")[0]
            == 200
        )
        assert (
            send(
                agent,
                workspace,
                "clarify",
                intent="ask",
                mentions=[workspace.human.endpoint_id],
                replyTo=original_id,
                requestId=mine,
                requestAction="clarify",
            )[0]
            == 201
        )
        personal = human.call("GET", "/v3/requests")[1]["requests"]
        question, main = (
            next(r for r in personal if r["parentRequestId"] == mine),
            next(r for r in personal if r["requestId"] == mine),
        )
        assert question["state"] == main["state"] == "open"
        assert main["overdue"] is True and question["overdue"] is False
        assert [fact["kind"] for fact in main["evidence"]] == ["ack", "progress"]
        assert (
            send(human, workspace, "clarification-answer", replyTo=question["messageId"])[0] == 201
        )
        status, answer = send(agent, workspace, "answer", replyTo=original_id, requestId=mine)
        assert status == 201
        assert send(agent, workspace, "answer", replyTo=original_id, requestId=mine) == (
            200,
            answer,
        )
        error(
            send(agent, workspace, "extra-answer", replyTo=original_id, requestId=mine),
            409,
            "request_resolved",
        )
        status, followup = send(
            human,
            workspace,
            "follow-up",
            intent="ask",
            mentions=[primary.endpoint_id],
            replyTo=answer["messageId"],
        )
        assert status == 201
        followup_request = next(
            request
            for request in agent.call("GET", "/v3/requests")[1]["requests"]
            if request["messageId"] == followup["messageId"]
        )
        assert followup_request["parentRequestId"] == mine and followup_request["requestId"] != mine
        assert command(peer, workspace, "decline", requestId=theirs, reason="Unavailable")[0] == 200
        status, later = send(
            human, workspace, "later", intent="ask", mentions=[primary.endpoint_id]
        )
        assert status == 201
        owed = agent.call("GET", "/v3/requests")[1]["requests"][0]["requestId"]
        assert (
            send(
                human,
                workspace,
                "redirect",
                intent="ask",
                mentions=[secondary.endpoint_id],
                replyTo=later["messageId"],
                requestId=owed,
                requestAction="redirect",
            )[0]
            == 201
        )
        redirected = peer.call("GET", "/v3/requests")[1]["requests"][0]
        assert redirected["parentRequestId"] == owed
        route = f"/v3/requests/{redirected['requestId']}/actions"
        cancellation = {"action": "cancel", "idempotencyKey": "cancel-ledger", "reason": "Obsolete"}
        assert human.call("POST", route, cancellation)[1]["state"] == "cancelled"
        assert human.call("POST", route, cancellation)[0] == 200
        error(agent.call("POST", route, cancellation), 404, "not_found")
    with start_service(workspace) as service, closing(client(service, workspace.human)) as human:
        human.negotiate()
        ledger = {r["requestId"]: r for r in human.call("GET", "/v3/requests")[1]["requests"]}
        assert (
            ledger[mine]["state"] == "answered"
            and ledger[mine]["resolutionMessageId"] == answer["messageId"]
        )
        assert ledger[theirs]["state"] == "declined" and ledger[theirs]["reason"] == "Unavailable"
        assert ledger[owed]["state"] == "cancelled"


def test_volunteer_race_and_wake_budget_are_independent(workspace):
    first, second = workspace.agents
    with start_service(workspace) as service, ExitStack() as stack:
        human, agent, peer = [
            stack.enter_context(closing(client(service, endpoint)))
            for endpoint in (workspace.human, first, second)
        ]
        for endpoint in (human, agent, peer):
            endpoint.negotiate()
        _, initial = send(human, workspace, "no-opt-in", intent="ask", mentions=[first.endpoint_id])
        no_grant = agent.call("GET", "/v3/requests")[1]["requests"][0]
        assert no_grant["messageId"] == initial["messageId"]
        error(consume(agent, workspace, no_grant["requestId"]), 409, "wake_unavailable")
        assert command(human, workspace, "setWakeBudget", limit=2)[0] == 200
        assert (
            send(agent, workspace, "ordinary-tag", version=2, mentions=[second.endpoint_id])[0]
            == 201
        )
        status, untagged = send(
            human, workspace, "optional", version=2, text="The string @agent-claude is literal."
        )
        assert status == 201
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda pair: send(
                        pair[0],
                        workspace,
                        pair[1],
                        version=2,
                        volunteer=True,
                        replyTo=untagged["messageId"],
                    ),
                    [(agent, "volunteer-first"), (peer, "volunteer-second")],
                )
            )
        assert sorted(status for status, _ in results) == [201, 409]
        assert (
            next(p for status, p in results if status == 409)["error"]["code"]
            == "optional_turn_unavailable"
        )
        with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
            assert db.execute("SELECT COUNT(*) FROM room_wakes").fetchone() == (0,)
        status, directed = send(
            human,
            workspace,
            "directed",
            version=2,
            intent="ask",
            mentions=[first.endpoint_id, second.endpoint_id],
        )
        assert status == 201
        seen_payload = dict(messageId=directed["messageId"], revision=1, evidence="human-visible")
        assert human.call("POST", "/v3/seen-receipts", seen_payload)[0] == 200
        q1 = agent.call("GET", "/v3/requests")[1]["requests"][0]["requestId"]
        q2 = peer.call("GET", "/v3/requests")[1]["requests"][0]["requestId"]
        error(consume(peer, workspace, q1), 404, "not_found")
        error(consume(agent, workspace, q1, epoch=2), 409, "wake_unavailable")
        assert consume(agent, workspace, q1) == (200, dict(requestId=q1, epoch=1, granted=True))
        error(consume(agent, workspace, q1), 409, "wake_unavailable")
        _, recent = send(human, workspace, "new-optional", version=2)
        assert command(human, workspace, "pause", version=2)[1]["state"] == "paused"
        assert command(human, workspace, "resume", version=3)[1]["state"] == "open"
        error(consume(peer, workspace, q2), 409, "wake_unavailable")
        error(
            send(
                peer,
                workspace,
                "late-optional",
                version=4,
                volunteer=True,
                replyTo=recent["messageId"],
            ),
            409,
            "optional_turn_unavailable",
        )
        assert (
            send(
                human,
                workspace,
                "over-budget",
                version=4,
                intent="ask",
                mentions=[first.endpoint_id],
            )[0]
            == 201
        )
        q3 = agent.call("GET", "/v3/requests")[1]["requests"][0]["requestId"]
        error(consume(agent, workspace, q3), 409, "wake_unavailable")
        ledger = {
            r["requestId"]: r for r in human.call("GET", coordination(workspace))[1]["requests"]
        }
        assert (
            ledger[q1]["wakeState"] == "unknown"
            and ledger[q1]["wakeAttemptedAt"]
            and ledger[q2]["wakeState"] == "suppressed"
        )
        with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
            assert db.execute("SELECT COUNT(*) FROM room_wakes").fetchone() == (2,)


def test_coordinated_fork_and_registered_preview_recheck_source_access(workspace):
    recipient = workspace.agents[0]
    with start_service(workspace) as service, ExitStack() as stack:
        human, agent = [
            stack.enter_context(closing(client(service, endpoint)))
            for endpoint in (workspace.human, recipient)
        ]
        for peer in (human, agent):
            peer.negotiate()
        service.bind_source(workspace.topic_id, "notes", "v1", "A private source excerpt")
        anchor = dict(
            source=dict(
                kind="external", sourceId="notes", revision="v1", locator="file:///never-open"
            ),
            start=0,
            end=9,
            quote="A private",
        )
        status, anchored = send(
            human,
            workspace,
            "anchored",
            intent="ask",
            mentions=[recipient.endpoint_id],
            sourceAnchor=anchor,
        )
        assert status == 201
        source_message = anchored["messageId"]
        preview = f"/v3/messages/{source_message}/source?sourceId=notes&revision=v1"
        assert agent.call("GET", preview) == (
            200,
            dict(sourceId="notes", revision="v1", text="A private source excerpt", truncated=False),
        )
        error(agent.call("GET", preview.replace("notes", "other")), 404, "not_found")
        status, answer = send(agent, workspace, "fork-reply", replyTo=source_message)
        assert status == 201
        service.revoke_source(workspace.topic_id, "notes", "v1")
        error(agent.call("GET", preview), 404, "not_found")
        error(human.call("GET", f"/v3/messages/{answer['messageId']}"), 404, "not_found")
        assert human.call("GET", history(workspace))[1]["messages"] == []
        assert agent.call("GET", inbox(recipient))[1]["entries"] == []
        assert agent.call("GET", "/v3/requests")[1] == {"requests": []}
        error(send(agent, workspace, "must-not-surface", replyTo=source_message), 404, "not_found")


def test_direct_external_anchor_is_hidden_after_source_revocation(workspace):
    with start_service(workspace) as service, ExitStack() as stack:
        human = stack.enter_context(closing(client(service, workspace.human)))
        human.negotiate()
        token = service.ensure_direct_endpoint(
            "paired", "paired-direct", "paired-topic", guided=True
        )
        assert service.ensure_direct_endpoint("paired", "paired-direct", "paired-topic") == token
        agent = stack.enter_context(closing(Client(service.socket_path, token)))
        agent.negotiate()
        dest = dict(kind="direct", conversationId="paired-direct", topicId="paired-topic")
        service.bind_source("paired-topic", "notes", "v1", "Private notes")
        anchor = dict(
            source=dict(kind="external", sourceId="notes", revision="v1", locator="notes"),
            start=0,
            end=7,
            quote="Private",
        )
        plain = {
            **post(workspace, key="direct-anchor"),
            "destination": dest,
            "mentions": [],
            "intent": "send",
        }
        status, rooted = human.call("POST", "/v3/messages", {**plain, "sourceAnchor": anchor})
        assert status == 201
        status, nested = agent.call(
            "POST",
            "/v3/messages",
            {**plain, "idempotencyKey": "direct-reply", "replyTo": rooted["messageId"]},
        )
        assert status == 201
        service.revoke_source("paired-topic", "notes", "v1")
        assert (
            human.call(
                "GET", "/v3/conversations/direct/paired-direct/topics/paired-topic/messages"
            )[1]["messages"]
            == []
        )
        error(agent.call("GET", f"/v3/messages/{rooted['messageId']}"), 404, "not_found")
        error(human.call("GET", f"/v3/messages/{nested['messageId']}"), 404, "not_found")
        with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
            assert db.execute("SELECT guided FROM endpoints WHERE id = 'paired'").fetchone() == (1,)


def test_management_authority_does_not_cross_rooms(workspace):
    lead, replacement = workspace.agents
    with sqlite3.connect(workspace.path / "messages.db") as db:
        db.execute(
            "INSERT INTO conversations(id, kind, name, coordinator) VALUES ('review', 'room', 'Review', ?)",
            (lead.endpoint_id,),
        )
        db.execute("INSERT INTO topics(id, conversation) VALUES ('review-topic', 'review')")
        db.executemany(
            "INSERT INTO membership VALUES ('review', ?, 1, 1, 1, 0)",
            [(lead.endpoint_id,), (replacement.endpoint_id,)],
        )
        db.commit()
    with start_service(workspace) as service, ExitStack() as stack:
        human, agent, next_lead = [
            stack.enter_context(closing(client(service, endpoint)))
            for endpoint in (workspace.human, lead, replacement)
        ]
        for peer in (human, agent, next_lead):
            peer.negotiate()
        error(command(agent, workspace, "pause"), 403, "forbidden")
        error(human.call("GET", "/v3/rooms/review/coordination"), 404, "not_found")
        result = human.call(
            "POST",
            "/v3/rooms/review/actions",
            dict(
                action="recover",
                expectedVersion=1,
                idempotencyKey="review-recovery",
                endpointId=replacement.endpoint_id,
                confirmRoomId="review",
                reason="Room lead unavailable",
            ),
        )
        assert result == (200, {"recovered": True, "roomId": "review"})
        assert (
            next_lead.call("GET", "/v3/rooms/review/coordination")[1]["coordinatorEndpointId"]
            == replacement.endpoint_id
        )
        assert (
            human.call("GET", coordination(workspace))[1]["coordinatorEndpointId"]
            == workspace.human.endpoint_id
        )
        error(human.call("GET", "/v3/rooms/review/coordination"), 404, "not_found")


def test_v1_upgrade_backfills_existing_requests_without_resending(workspace):
    asked = {
        **post(workspace, key="v1-request"),
        "mentions": [agent.endpoint_id for agent in workspace.agents],
    }
    with start_service(workspace) as service, closing(client(service, workspace.human)) as human:
        human.negotiate()
        status, receipt = human.call("POST", "/v3/messages", asked)
        assert status == 201
    with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
        # Simulate the earlier schema after a committed M2 request.
        for table in (
            "action_holds",
            "room_wakes",
            "optional_slots",
            "room_fork_sources",
            "request_actions",
            "request_evidence",
            "request_details",
            "room_authority_audit",
            "room_actions",
            "room_topic_names",
            "room_membership_epochs",
            "room_policy",
        ):
            db.execute(f"DROP TABLE {table}")
        db.execute("PRAGMA user_version = 1")
        db.commit()
    with start_service(workspace) as service, closing(client(service, workspace.human)) as human:
        human.negotiate()
        assert human.call("POST", "/v3/messages", asked) == (200, receipt)
        status, ledger = human.call("GET", "/v3/requests")
        assert status == 200 and len(ledger["requests"]) == 2
        ids = {
            request["recipientEndpointId"]: request["requestId"] for request in ledger["requests"]
        }
        assert len(set(ids.values())) == 2
        assert all(
            request["messageId"] == receipt["messageId"] and request["state"] == "open"
            for request in ledger["requests"]
        )
        hold_route = f"/v3/action-holds/{workspace.human.endpoint_id}/migrated-hold"
        hold = dict(
            messageId=receipt["messageId"],
            revision=1,
            viewerEndpointId=workspace.agents[0].endpoint_id,
            condition="seen",
        )
        assert human.call("POST", hold_route, hold)[1]["state"] == "pending"
        assert (
            human.call("GET", f"/v3/action-holds?messageId={receipt['messageId']}")[1]["holds"][0][
                "actionId"
            ]
            == "migrated-hold"
        )

        assert (
            roster(human.call("GET", coordination(workspace))[1], workspace.human.endpoint_id)[
                "epoch"
            ]
            == 1
        )
    with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
        # Re-enter the v1 migration with data already backfilled, as a stale opener can do.
        db.execute("PRAGMA user_version = 1")
        db.commit()
    with start_service(workspace) as service, closing(client(service, workspace.human)) as human:
        human.negotiate()
        status, ledger = human.call("GET", "/v3/requests")
        assert status == 200
        assert {
            request["recipientEndpointId"]: request["requestId"] for request in ledger["requests"]
        } == ids
        assert human.call("GET", hold_route)[1]["state"] == "pending"


@pytest.mark.parametrize("upgrade", [False, True], ids=["live", "schema-2"])
@pytest.mark.parametrize("branch", ["directed", "optional", "ordinary"])
def test_answer_and_descendants_require_parent_access_in_current_epoch(workspace, upgrade, branch):
    scoped_id = "native-answer-observer"
    with start_service(workspace) as service, ExitStack() as stack:
        human, author = [
            stack.enter_context(closing(client(service, endpoint)))
            for endpoint in (workspace.human, workspace.agents[0])
        ]
        token = service.ensure_direct_endpoint(scoped_id, "observer-dm", "observer-private-topic")
        service.add_consumer(scoped_id, "observer-consumer", scope="observer-dm")
        scoped = stack.enter_context(closing(Client(service.socket_path, token)))
        for peer in (human, author, scoped):
            peer.negotiate()
        assert command(human, workspace, "invite", endpointId=scoped_id, brief="Observe")[0] == 200
        intent, mentions = {
            "directed": ("ask", [workspace.agents[0].endpoint_id, scoped_id]),
            "optional": ("send", []),
            "ordinary": ("send", [scoped_id]),
        }[branch]
        status, question = send(
            human,
            workspace,
            "prior-epoch-question",
            version=2,
            intent=intent,
            mentions=mentions,
        )
        assert status == 201
        parent = question["messageId"]
        assert scoped.call("GET", f"/v3/messages/{parent}")[0] == 200
        assert command(human, workspace, "remove", version=2, endpointId=scoped_id)[0] == 200
        assert (
            command(
                human,
                workspace,
                "invite",
                version=3,
                key="reinvite-observer",
                endpointId=scoped_id,
                brief="Observe current questions",
            )[0]
            == 200
        )
        authority = {} if branch == "optional" else {"expectedVersion": 4}
        contribution = {
            **post(workspace, key="prior-epoch-answer", replyTo=parent, **authority),
            "intent": "send",
            "mentions": [],
            "body": {"text": "An answer that reveals the earlier question"},
        }
        status, reply = author.call("POST", "/v3/messages", contribution)
        assert status == 201
        answer = reply["messageId"]
        # A legacy write of the next reply must inherit the existing protection.
        followup = {
            **post(workspace, key="continuation", replyTo=answer),
            "intent": "send",
            "mentions": [],
        }
        status, newest = human.call("POST", "/v3/messages", followup)
        assert status == 201
        descendant = newest["messageId"]
        status, public = send(
            human,
            workspace,
            "new-epoch-root",
            version=4,
            intent="ask",
            mentions=[scoped_id],
            text="A current question",
        )
        assert status == 201
        public_id = public["messageId"]

    if upgrade:
        with closing(sqlite3.connect(workspace.path / "messages.db")) as db:
            db.execute("DELETE FROM room_fork_sources")
            db.execute("DROP TABLE action_holds")
            db.execute("PRAGMA user_version = 2")
            db.commit()

    with start_service(workspace) as service, ExitStack() as stack:
        human = stack.enter_context(closing(client(service, workspace.human)))
        human.negotiate()
        scoped = stack.enter_context(closing(Client(service.socket_path, token)))
        scoped.negotiate()
        assert human.call("GET", f"/v3/messages/{answer}")[1]["replyTo"] == parent
        assert human.call("GET", f"/v3/messages/{descendant}")[1]["replyTo"] == answer
        for message in (parent, answer, descendant):
            error(scoped.call("GET", f"/v3/messages/{message}"), 404, "not_found")
        page = scoped.call("GET", history(workspace))[1]
        assert [message["messageId"] for message in page["messages"]] == [public_id]
        mailbox = scoped.call("GET", "/v3/inbox?consumerId=observer-consumer&after=0")[1]
        assert [entry["message"]["messageId"] for entry in mailbox["entries"]] == [public_id]
        assert scoped.call("GET", f"/v3/action-holds?messageId={public_id}") == (200, {"holds": []})
        assert (
            scoped.call(
                "GET", "/v3/conversations/direct/observer-dm/topics/observer-private-topic/messages"
            )[0]
            == 200
        )
