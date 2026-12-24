"""Exercise the real private HTTP socket, SQLite projections and restart boundaries."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import stat
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from macpd.api import DropResponse, bootstrap_workspace, start_service
from macpd.store.kernel import Store

_OFFER = {
    "supported": [{"major": 3, "minMinor": 0, "maxMinor": 0}],
    "capabilities": ["events", "seen-receipts", "guided-conversation"],
}


class Client(http.client.HTTPConnection):
    def __init__(self, path, token):
        super().__init__("macpd-local", timeout=2)
        self.path = str(path)
        self.token = token
        self.session = None

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)

    def call(self, method, path, payload=None, **headers):
        self.request(
            method,
            path,
            None if payload is None else json.dumps(payload, ensure_ascii=False).encode(),
            self.headers(**headers),
        )
        response = self.getresponse()
        assert response.getheader("Cache-Control") == "no-store"
        return response.status, json.loads(response.read())

    def headers(self, **extra):
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json; charset=utf-8",
            **({"MACP-Session": self.session} if self.session else {}),
            **extra,
        }

    def negotiate(self, offer=_OFFER):
        status, result = self.call("POST", "/v3/sessions", offer)
        assert status == 200, result
        self.session = result["sessionId"]
        return result


@pytest.fixture
def workspace():
    # AF_UNIX has a short path bound on macOS. Pytest's per-test paths can exceed it.
    with tempfile.TemporaryDirectory(
        prefix="m3-", dir="/private/tmp" if os.path.isdir("/private/tmp") else "/tmp"
    ) as root:
        yield bootstrap_workspace(root)


def client(service, endpoint):
    return Client(service.socket_path, endpoint.token)


def post(workspace, key="post-1", **extra):
    return dict(
        destination=dict(kind="room", conversationId=workspace.room_id, topicId=workspace.topic_id),
        body={"text": "A🐈\r\nB"},
        intent="ask",
        mentions=[workspace.agents[0].endpoint_id],
        idempotencyKey=key,
        **extra,
    )


def history(workspace):
    return f"/v3/conversations/room/{workspace.room_id}/topics/{workspace.topic_id}/messages"


def inbox(endpoint):
    return f"/v3/inbox?consumerId={endpoint.consumer_id}"


def seen(message_id):
    return f"/v3/messages/{message_id}/seen-receipts?revision=1"


def error(response, status, code):
    actual, payload = response
    assert actual == status
    assert payload["error"]["code"] == code
    assert payload["error"]["requestId"]
    return payload["error"]


def test_private_storage_and_connection_bound_negotiation(workspace):
    with start_service(workspace) as service:
        assert stat.S_IMODE(workspace.path.stat().st_mode) == 0o700
        assert stat.S_IMODE(service.socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE((workspace.path / "credentials.json").stat().st_mode) == 0o600
        assert stat.S_IMODE((workspace.path / "messages.db").stat().st_mode) == 0o600
        with pytest.raises(BlockingIOError):
            start_service(workspace)
        with sqlite3.connect(workspace.path / "messages.db") as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert workspace.human.token not in "\n".join(db.iterdump())
        human = client(service, workspace.human)
        error(human.call("GET", history(workspace)), 401, "unauthorized")
        error(
            human.call(
                "POST",
                "/v3/sessions",
                {
                    "supported": [
                        {"major": 4, "minMinor": 0, "maxMinor": 1},
                    ],
                    "capabilities": [],
                },
            ),
            426,
            "incompatible_version",
        )
        negotiation = human.negotiate()
        assert negotiation["endpointId"] == workspace.human.endpoint_id
        assert negotiation["consumerIds"] == [workspace.human.consumer_id]
        other = client(service, workspace.human)
        other.session = human.session
        error(other.call("GET", history(workspace)), 401, "unauthorized")
        assert human.call("GET", history(workspace))[0] == 200
        human.close()
        error(human.call("GET", history(workspace)), 401, "unauthorized")
    assert not service.socket_path.exists()


def test_unauthorized_post_drains_a_split_request_before_closing(workspace, monkeypatch):
    checking = threading.Event()
    authenticate = Store.authenticate

    def observe(store, token):
        if token == "revoked-test-credential":
            checking.set()
        return authenticate(store, token)

    monkeypatch.setattr(Store, "authenticate", observe)
    raw = json.dumps(_OFFER).encode()
    headers = (
        "POST /v3/sessions HTTP/1.1\r\n"
        "Host: macpd-local\r\n"
        "Authorization: Bearer revoked-test-credential\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(raw)}\r\n\r\n"
    ).encode()
    with start_service(workspace) as service, closing(socket.socket(socket.AF_UNIX)) as peer:
        peer.connect(str(service.socket_path))
        peer.sendall(headers)
        assert checking.wait(2)
        peer.settimeout(0.25)
        with pytest.raises(TimeoutError):
            peer.recv(1)
        peer.settimeout(2)
        peer.sendall(raw)
        with closing(http.client.HTTPResponse(peer)) as response:
            response.begin()
            error((response.status, json.loads(response.read())), 401, "unauthorized")
            assert response.getheader("Connection") == "close"


@pytest.mark.parametrize("backlog", [None, 48])
def test_a_burst_of_connections_from_one_client_is_served(workspace, monkeypatch, backlog):
    from macpd.api import LISTEN_BACKLOG
    from macpd.api import service as service_module

    held, release = threading.Event(), threading.Event()
    process_request = service_module._UnixServer.process_request

    def hold(server, request, address):
        # Stop accepting after the first connection, so the rest wait in the socket's queue.
        if not held.is_set():
            held.set()
            release.wait(5)
        process_request(server, request, address)

    monkeypatch.setattr(service_module._UnixServer, "process_request", hold)
    options = {} if backlog is None else {"backlog": backlog}
    burst = 32
    with start_service(workspace, **options) as service, ExitStack() as stack:
        assert service._server.request_queue_size == (backlog or LISTEN_BACKLOG)
        clients = [
            stack.enter_context(closing(client(service, workspace.human))) for _ in range(burst)
        ]
        try:
            clients[0].connect()
            assert held.wait(2)
            # With socketserver's default backlog of 5, these were refused.
            for each in clients[1:]:
                each.connect()
        finally:
            release.set()
        with ThreadPoolExecutor(burst) as pool:
            served = list(pool.map(lambda each: each.negotiate()["endpointId"], clients))
    assert served == [workspace.human.endpoint_id] * burst


@pytest.mark.parametrize("backlog", [0, -1, True, 1.5])
def test_the_listen_backlog_must_be_a_positive_count(workspace, backlog):
    with pytest.raises(ValueError, match="listen backlog"):
        start_service(workspace, backlog=backlog)


def test_commit_before_lost_response_and_restart(workspace):
    def fault(phase):
        if phase == "after_commit":
            raise DropResponse

    payload = post(workspace)
    with start_service(workspace, fault=fault) as service:
        human = client(service, workspace.human)
        generation = human.negotiate()["generation"]
        with pytest.raises(http.client.RemoteDisconnected):
            human.call("POST", "/v3/messages", payload)
    reopened = bootstrap_workspace(workspace.path)
    assert reopened == workspace
    with start_service(reopened) as service:
        human = client(service, workspace.human)
        assert human.negotiate()["generation"] != generation
        status, recovered = human.call(
            "POST", "/v3/messages", dict(reversed(list(payload.items())))
        )
        assert status == 200
        assert recovered["topicPosition"] == 1
        assert human.call("POST", "/v3/messages", payload) == (200, recovered)
        error(
            human.call("POST", "/v3/messages", {**payload, "body": {"text": "different"}}),
            409,
            "idempotency_conflict",
        )
        _, page = human.call("GET", history(workspace))
        assert [message["messageId"] for message in page["messages"]] == [recovered["messageId"]]
        with sqlite3.connect(workspace.path / "messages.db") as db:
            assert db.execute("SELECT COUNT(*) FROM obligations").fetchone() == (1,)
            assert db.execute("SELECT COUNT(*) FROM inbox").fetchone() == (1,)
            assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)


def test_full_storage_rollback_and_duplicate_serialisation(workspace):
    failed = False

    def fault(phase):
        nonlocal failed
        if phase == "before_commit" and not failed:
            failed = True
            raise sqlite3.OperationalError("database or disk is full")

    payload = post(workspace)
    with start_service(workspace, fault=fault) as service, ExitStack() as connections:
        human = connections.enter_context(closing(client(service, workspace.human)))
        human.negotiate()
        error(human.call("POST", "/v3/messages", payload), 503, "storage_unavailable")
        with sqlite3.connect(workspace.path / "messages.db") as db:
            for table in ("messages", "obligations", "inbox", "events"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)

        # Establish sessions in sequence to keep the socket accept queue out of
        # the race. The workers then submit the same POST together.
        contenders = []
        for _ in range(8):
            contender = connections.enter_context(closing(client(service, workspace.human)))
            contender.negotiate()
            contenders.append(contender)

        ready = threading.Barrier(len(contenders), timeout=5)

        def retry(contender):
            ready.wait()
            return contender.call("POST", "/v3/messages", payload)

        with ThreadPoolExecutor(max_workers=len(contenders)) as pool:
            results = list(pool.map(retry, contenders))
        assert sorted(status for status, _ in results) == [200] * 7 + [201]
        assert all(receipt == results[0][1] for _, receipt in results)
        assert results[0][1]["topicPosition"] == 1


def test_inbox_gaps_separate_consumers_and_entitlement_epoch(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        agent = client(service, workspace.agents[0])
        other = client(service, workspace.agents[1])
        for peer in (human, agent, other):
            peer.negotiate()
        recipient = workspace.agents[0]
        service.add_consumer(recipient.endpoint_id, "observer")
        agent.negotiate()
        receipt = dict(consumerId=recipient.consumer_id, through=2)
        _, first = human.call("POST", "/v3/messages", post(workspace, key="first"))
        human.call("POST", "/v3/messages", post(workspace, key="second"))
        error(other.call("GET", inbox(recipient)), 404, "not_found")
        error(other.call("POST", "/v3/inbox/receipts", receipt), 404, "not_found")
        assert other.call("GET", inbox(workspace.agents[1]))[1]["entries"] == []
        assert agent.call("GET", inbox(recipient) + "&after=1")[1]["nextAfter"] == 2
        error(agent.call("POST", "/v3/inbox/receipts", receipt), 409, "receipt_gap")
        page = agent.call("GET", inbox(recipient) + "&after=0&limit=1")[1]
        delivery_id = page["entries"][0]["deliveryId"]
        assert page["entries"][0]["message"]["messageId"] == first["messageId"]
        assert agent.call("POST", "/v3/inbox/receipts", receipt)[1]["confirmedThrough"] == 2
        error(
            agent.call("POST", "/v3/inbox/receipts", dict(consumerId="observer", through=2)),
            409,
            "receipt_gap",
        )
        replay = agent.call("GET", inbox(recipient) + "&after=0")[1]
        assert replay["entries"][0]["deliveryId"] == delivery_id
        service.set_membership(recipient.endpoint_id, workspace.room_id, active=False)
        page = agent.call("GET", inbox(recipient) + "&after=0&limit=1")[1]
        assert (page["entries"], page["nextAfter"], page["highWater"]) == ([], 1, 2)
        error(agent.call("GET", f"/v3/messages/{first['messageId']}"), 404, "not_found")
        assert (
            agent.call(
                "POST",
                "/v3/inbox/receipts",
                dict(consumerId="observer", through=2),
            )[1]["confirmedThrough"]
            == 2
        )
        service.set_membership(recipient.endpoint_id, workspace.room_id, active=True)
        assert agent.call("GET", history(workspace))[1]["highWater"] == 0
        third = human.call("POST", "/v3/messages", post(workspace, key="third"))[1]
        assert (
            agent.call("GET", inbox(recipient) + "&after=0")[1]["entries"][0]["message"][
                "messageId"
            ]
            == third["messageId"]
        )
        with sqlite3.connect(workspace.path / "messages.db") as db:
            assert db.execute("SELECT DISTINCT state FROM obligations").fetchall() == [("pending",)]


def test_events_catch_up_and_credential_revocation(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        human.negotiate()
        recipient = workspace.agents[0]
        reader = client(service, recipient)
        reader.negotiate()
        human.call("POST", "/v3/messages", post(workspace, key="before"))
        reader.request(
            "GET",
            f"/v3/events?consumerId={recipient.consumer_id}&after=0",
            headers=reader.headers(),
        )
        response = reader.getresponse()
        assert response.status == 200

        def hint():
            event_id = int(response.readline().split(b": ")[1])
            assert response.readline() == b"event: hint\n"
            event = json.loads(response.readline().split(b": ", 1)[1])
            assert response.readline() == b"\n"
            assert event == dict(kind="inbox", cursor=event_id, consumerId=recipient.consumer_id)
            return event_id

        assert hint() == 1
        human.call("POST", "/v3/messages", post(workspace, key="after"))
        assert hint() == 2
        service.revoke_credential(recipient.endpoint_id)
        assert response.read() == b""
        error(client(service, recipient).call("POST", "/v3/sessions", _OFFER), 401, "unauthorized")


def test_history_room_capabilities_direct_and_seen(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        human.negotiate()
        agent = client(service, workspace.agents[0])
        agent.negotiate()
        _, first = human.call(
            "POST", "/v3/messages", post(workspace, key="first", expectedVersion=1)
        )
        room = f"/v3/rooms/{workspace.room_id}"
        patch = {"expectedVersion": 1, "changes": {"name": "Changed"}}
        error(agent.call("PATCH", room, patch), 403, "forbidden")
        assert human.call("PATCH", room, patch)[1]["revision"] == 2
        assert human.call(
            "POST", "/v3/messages", post(workspace, key="first", expectedVersion=1)
        ) == (200, first)
        error(
            human.call("POST", "/v3/messages", post(workspace, key="other", expectedVersion=1)),
            409,
            "stale_version",
        )
        human.call("POST", "/v3/messages", post(workspace, key="second"))
        status, page = human.call("GET", history(workspace) + "?limit=1")
        assert (status, page["nextAfter"], page["highWater"]) == (200, 1, 2)
        human.call("POST", "/v3/messages", post(workspace, key="third"))
        assert human.call("GET", history(workspace) + "?after=1&through=2")[1]["nextAfter"] == 2
        error(human.call("GET", history(workspace) + "?after=3&through=2"), 400, "invalid_cursor")
        error(human.call("GET", history(workspace) + "?limit=2&limit=3"), 400, "invalid_request")
        first_id = first["messageId"]
        report = dict(messageId=first_id, revision=1, evidence="human-visible")
        error(agent.call("POST", "/v3/seen-receipts", report), 403, "forbidden")
        recorded = human.call("POST", "/v3/seen-receipts", report)[1]
        assert human.call(
            "POST", "/v3/seen-receipts", {**report, "evidence": "human-accessibility-focus"}
        ) == (200, recorded)
        assert agent.call("GET", seen(first_id))[1]["receipts"] == [recorded]
        agent.negotiate({**_OFFER, "capabilities": []})
        error(agent.call("GET", seen(first_id)), 409, "unsupported_capability")
        service.add_direct(
            "direct-1", "d-topic", (workspace.human.endpoint_id, workspace.agents[0].endpoint_id)
        )
        payload = post(workspace, key="direct")
        payload["destination"] = dict(kind="direct", conversationId="direct-1", topicId="d-topic")
        _, direct = human.call("POST", "/v3/messages", payload)
        uninvited = client(service, workspace.agents[1])
        uninvited.negotiate()
        error(uninvited.call("GET", f"/v3/messages/{direct['messageId']}"), 404, "not_found")
        error(
            agent.call("GET", history(workspace).replace(workspace.topic_id, "d-topic")),
            404,
            "not_found",
        )


def test_lease_replacement_fences_prior_sessions(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        human.negotiate()
        human.call("POST", "/v3/messages", post(workspace))
        recipient = workspace.agents[0]
        adapter = client(service, recipient)
        adapter.negotiate()
        assert adapter.call("GET", inbox(recipient))[1]["nextAfter"] == 1
        service.fence_consumer(recipient.consumer_id)
        receipt = dict(consumerId=recipient.consumer_id, through=1)
        error(adapter.call("POST", "/v3/inbox/receipts", receipt), 401, "unauthorized")
        adapter.negotiate()
        error(adapter.call("POST", "/v3/inbox/receipts", receipt), 409, "receipt_gap")
        adapter.call("GET", inbox(recipient))
        assert adapter.call("POST", "/v3/inbox/receipts", receipt)[1]["confirmedThrough"] == 1


def test_lens_anchor_scalar_offsets_inheritance_and_revocation(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        agent = client(service, workspace.agents[0])
        human.negotiate()
        agent.negotiate()
        _, source = human.call("POST", "/v3/messages", post(workspace, key="source"))
        anchor = dict(
            source=dict(kind="message", messageId=source["messageId"], revision=1),
            start=1,
            end=4,
            quote="🐈\r\n",
        )
        invalid = {**anchor, "end": 5}
        error(
            human.call(
                "POST", "/v3/messages", post(workspace, key="invalid", sourceAnchor=invalid)
            ),
            400,
            "invalid_request",
        )
        _, question = human.call(
            "POST", "/v3/messages", post(workspace, key="question", sourceAnchor=anchor)
        )
        reply = post(workspace, key="reply", replyTo=question["messageId"])
        reply.update(intent="send", mentions=[], body={"text": "A reply"})
        status, receipt = agent.call("POST", "/v3/messages", reply)
        assert status == 201
        assert (
            human.call("GET", f"/v3/messages/{receipt['messageId']}")[1]["sourceAnchor"] == anchor
        )
        _, human_inbox = human.call("GET", inbox(workspace.human))
        assert human_inbox["entries"][0]["message"]["sourceAnchor"] == anchor

        service.bind_source(workspace.topic_id, "book", "v1", "One🐈")
        external = dict(
            source=dict(kind="external", sourceId="book", revision="v1", locator="page 1"),
            start=3,
            end=4,
            quote="🐈",
        )
        _, second = human.call(
            "POST", "/v3/messages", post(workspace, key="external", sourceAnchor=external)
        )
        endpoint = f"/v3/messages/{second['messageId']}"
        assert agent.call("GET", endpoint)[1]["sourceAnchor"] == external
        service.revoke_source(workspace.topic_id, "book", "v1")
        assert "sourceAnchor" not in agent.call("GET", endpoint)[1]


def test_request_and_page_byte_limits(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        human.negotiate()
        uri = "/v3/messages"

        def raw_post(raw):
            human.request("POST", uri, raw, headers=human.headers())
            response = human.getresponse()
            return response.status, json.loads(response.read())

        error(raw_post(b'{"intent":"ask","intent":"send"}'), 400, "invalid_request")
        error(raw_post(b'{"title":"\\ud800"}'), 400, "invalid_request")
        error(human.call("GET", "/" + "a" * 4096), 413, "payload_too_large")
        human.negotiate()
        error(human.call("GET", "/v3/inbox", **{"x-large": "a" * 16384}), 413, "payload_too_large")
        human.negotiate()
        human.putrequest("POST", uri)
        for name, value in human.headers(**{"Content-Length": "262145"}).items():
            human.putheader(name, value)
        human.endheaders()
        response = human.getresponse()
        error((response.status, json.loads(response.read())), 413, "payload_too_large")
        human.negotiate()
        for i in range(10):
            payload = post(workspace, key=f"large-{i}")
            payload["body"]["text"] = "🐈" * 32768
            assert human.call("POST", uri, payload)[0] == 201
        agent = client(service, workspace.agents[0])
        agent.negotiate()
        for peer, endpoint, items in (
            (human, history(workspace) + "?limit=100", "messages"),
            (agent, inbox(workspace.agents[0]) + "&limit=100", "entries"),
        ):
            peer.request("GET", endpoint, headers=peer.headers())
            response = peer.getresponse()
            raw = response.read()
            assert len(raw) <= 1024 * 1024
            page = json.loads(raw)
            assert len(page[items]) == page["nextAfter"] == 7
            assert page["highWater"] == 10
            assert len(peer.call("GET", endpoint + "&after=7")[1][items]) == 3


def test_direct_send_and_reply_do_not_create_directed_work(workspace):
    agent = workspace.agents[0]
    with start_service(workspace) as service:
        service.add_direct(
            "sample-direct", "directTopic", (workspace.human.endpoint_id, agent.endpoint_id)
        )
        human = client(service, workspace.human)
        receiver = client(service, agent)
        human.negotiate()
        receiver.negotiate()

        payload = {
            **post(workspace, key="fyi"),
            "destination": {
                "kind": "direct",
                "conversationId": "sample-direct",
                "topicId": "directTopic",
            },
            "intent": "send",
            "mentions": [],
        }
        status, original = human.call("POST", "/v3/messages", payload)
        assert status == 201
        status, reply = receiver.call(
            "POST",
            "/v3/messages",
            {
                **payload,
                "idempotencyKey": "reply",
                "replyTo": original["messageId"],
            },
        )
        assert status == 201
        assert (
            receiver.call("GET", inbox(agent))[1]["entries"][0]["message"]["messageId"]
            == original["messageId"]
        )
        assert (
            human.call("GET", inbox(workspace.human))[1]["entries"][0]["message"]["messageId"]
            == reply["messageId"]
        )
        with sqlite3.connect(workspace.path / "messages.db") as db:
            assert db.execute("SELECT COUNT(*) FROM obligations").fetchone() == (0,)


@pytest.mark.parametrize("action", ["revoke_credential", "rotate_credential"])
def test_credential_change_file_failure_is_fail_closed(workspace, monkeypatch, action):
    from macpd.store import kernel

    agent = workspace.agents[0]
    credential_file = workspace.path / "credentials.json"
    former = credential_file.read_bytes()

    def failed_save(*_):
        raise OSError("injected private write failure")

    with start_service(workspace) as service:
        old = client(service, agent)
        old.negotiate()
        with monkeypatch.context() as faults:
            faults.setattr(kernel, "save_credentials", failed_save)
            with pytest.raises(OSError, match="injected private write failure"):
                getattr(service, action)(agent.endpoint_id)
        assert credential_file.read_bytes() == former
        error(old.call("GET", inbox(agent)), 401, "unauthorized")
        with sqlite3.connect(workspace.path / "messages.db") as db:
            assert db.execute(
                "SELECT generation FROM credential_grants WHERE endpoint = ?",
                (agent.endpoint_id,),
            ).fetchone() == (2,)
            assert agent.token not in "\n".join(db.iterdump())

    reopened = bootstrap_workspace(workspace.path)
    assert reopened.agents[0].token == ""
    with start_service(reopened) as service:
        error(client(service, agent).call("POST", "/v3/sessions", _OFFER), 401, "unauthorized")
        token = service.rotate_credential(agent.endpoint_id)
        assert Client(service.socket_path, token).negotiate()["endpointId"] == agent.endpoint_id
        error(client(service, agent).call("POST", "/v3/sessions", _OFFER), 401, "unauthorized")
    assert bootstrap_workspace(workspace.path).agents[0].token == token


def test_partial_bootstrap_recovers_and_newer_schema_is_untouched(workspace, monkeypatch):
    from macpd.api import IncompatibleStoreError
    from macpd.store import workspace as bootstrap_store

    partial = workspace.path / "partial"
    actual_save = bootstrap_store.save_credentials

    def fail_after_persist(home, credentials):
        actual_save(home, credentials)
        raise OSError("interrupted after credential write")

    with monkeypatch.context() as faults:
        faults.setattr(bootstrap_store, "save_credentials", fail_after_persist)
        with pytest.raises(OSError, match="interrupted"):
            bootstrap_workspace(partial)
    orphan = json.loads((partial / "credentials.json").read_bytes())
    with sqlite3.connect(partial / "messages.db") as db:
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == []
    recovered = bootstrap_workspace(partial)
    assert recovered.human.token != orphan[recovered.human.endpoint_id]
    assert bootstrap_workspace(partial) == recovered
    with sqlite3.connect(partial / "messages.db") as db:
        db.execute("PRAGMA user_version = 99")
    db.close()
    contents = (partial / "messages.db").read_bytes()
    credential_bytes = (partial / "credentials.json").read_bytes()
    with pytest.raises(IncompatibleStoreError):
        bootstrap_workspace(partial)
    with pytest.raises(IncompatibleStoreError):
        start_service(recovered)
    assert (partial / "messages.db").read_bytes() == contents
    assert (partial / "credentials.json").read_bytes() == credential_bytes


def test_deep_workspace_uses_guarded_short_socket(workspace):
    deep = bootstrap_workspace(workspace.path / ("application-support-" * 7) / "profile")
    assert len(os.fsencode(deep.path / "macpd.sock")) > 103
    with start_service(deep) as service:
        path = service.socket_path
        assert len(os.fsencode(path)) <= 103
        assert path.parent != deep.path
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert client(service, deep.human).negotiate()["workspaceId"] == deep.workspace_id
        with pytest.raises(BlockingIOError):
            start_service(deep)
    assert not path.parent.exists()
    path.parent.mkdir(mode=0o700)
    path.symlink_to(deep.path / "messages.db")
    try:
        with pytest.raises(PermissionError):
            start_service(deep)
        assert path.is_symlink()
    finally:
        path.unlink()
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(path))
        path.chmod(0o600)
    with start_service(deep) as service:
        assert service.socket_path == path
        assert client(service, deep.human).negotiate()["workspaceId"] == deep.workspace_id
    assert not path.parent.exists()


def test_nested_lens_can_pick_only_exact_parent_sentence(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        human.negotiate()
        uri = "/v3/messages"

        def send(key, text, **fields):
            return human.call(
                "POST",
                uri,
                {
                    **post(workspace, key=key, **fields),
                    "intent": "send",
                    "mentions": [],
                    "body": {"text": text},
                },
            )

        def anchor(message, quote):
            return {
                "source": {
                    "kind": "message",
                    "messageId": message["messageId"],
                    "revision": 1,
                },
                "start": 0,
                "end": len(quote),
                "quote": quote,
            }

        first = send("first", "A cat.")[1]
        base = anchor(first, "A cat.")
        layer = send(
            "layer", "A🐈 walks. It stops.", replyTo=first["messageId"], sourceAnchor=base
        )[1]
        unrelated = send("other", "Another message.")[1]
        error(
            send(
                "retarget",
                "Wrong",
                replyTo=layer["messageId"],
                sourceAnchor=anchor(unrelated, "Another message."),
            ),
            400,
            "invalid_request",
        )
        nested = anchor(layer, "A🐈 walks.")
        status, next_question = send(
            "nested", "Where?", replyTo=layer["messageId"], sourceAnchor=nested
        )
        assert status == 201
        plain = send("ordinary-reply", "Here", replyTo=next_question["messageId"])[1]
        assert human.call("GET", f"{uri}/{plain['messageId']}")[1]["sourceAnchor"] == nested


def test_seen_hints_are_quiet_and_seen_page_survives_viewer_withdrawal(workspace):
    with start_service(workspace) as service:
        participants = (workspace.human, *workspace.agents)
        human, first, second = [client(service, endpoint) for endpoint in participants]
        for peer in (human, first, second):
            peer.negotiate()
        _, receipt = human.call("POST", "/v3/messages", post(workspace))
        message = receipt["messageId"]
        for peer in (first, second, human):
            evidence = "human-visible" if peer is human else "agent-turn-consumed"
            payload = dict(messageId=message, revision=1, evidence=evidence)
            status, recorded = peer.call("POST", "/v3/seen-receipts", payload)
            assert status == 200, recorded
            assert peer.call("POST", "/v3/seen-receipts", payload) == (200, recorded)
        path = seen(message) + "&limit=1"
        first_page = human.call("GET", path)[1]
        assert first_page["receipts"][0]["viewerEndpointId"] == participants[1].endpoint_id
        service.set_membership(participants[1].endpoint_id, workspace.room_id, active=False)
        next_page = human.call("GET", path + "&after=" + first_page["nextAfter"])[1]
        assert next_page["receipts"][0]["viewerEndpointId"] == participants[2].endpoint_id
        with sqlite3.connect(workspace.path / "messages.db") as db:
            assert db.execute(
                "SELECT COUNT(*) FROM events WHERE kind = 'seen-receipts' AND consumer = ?",
                (workspace.human.consumer_id,),
            ).fetchone() == (3,)
            assert db.execute("SELECT COUNT(*) FROM obligations").fetchone() == (1,)
            assert db.execute("SELECT COUNT(*) FROM inbox").fetchone() == (1,)


def test_guided_start_verifies_request_author_and_exact_step(workspace):
    with start_service(workspace) as service:
        human, guide, bystander = [
            client(service, endpoint) for endpoint in (workspace.human, *workspace.agents)
        ]
        for peer in (human, guide, bystander):
            peer.negotiate()
        uri = "/v3/messages"
        _, request = human.call("POST", uri, post(workspace, key="ask"))
        source = dict(kind="message", messageId=request["messageId"], revision=1)
        step = {
            "stepId": "unicode-step",
            "text": "What changed?",
            "anchor": dict(source=source, start=1, end=2, quote="🐈"),
        }
        plan = {
            "kind": "start",
            "answersMessageId": request["messageId"],
            "mode": "drill",
            "guideEndpointId": workspace.agents[0].endpoint_id,
            "planId": "guided-plan",
            "revision": 1,
            "source": source,
            "steps": [step],
        }

        def start(**changes):
            return {
                **post(workspace, key="guide-start", replyTo=request["messageId"]),
                "intent": "send",
                "mentions": [],
                "body": {"text": "A guided response", "guided": {**plan, **changes}},
            }

        error(bystander.call("POST", uri, start()), 403, "forbidden")
        error(
            bystander.call("POST", uri, start(guideEndpointId=workspace.agents[1].endpoint_id)),
            403,
            "forbidden",
        )
        error(guide.call("POST", uri, start(answersMessageId="different")), 400, "invalid_request")
        error(guide.call("POST", uri, start(steps=[step, step])), 400, "invalid_request")
        guide.negotiate({**_OFFER, "capabilities": ["events"]})
        error(guide.call("POST", uri, start()), 409, "unsupported_capability")
        guide.negotiate()
        status, accepted = guide.call("POST", uri, start())
        assert status == 201
        assert human.call("GET", f"{uri}/{accepted['messageId']}")[1]["body"]["guided"] == plan

        context = dict(
            planId="guided-plan", revision=1, stepId=step["stepId"], passage=step["text"]
        )
        question = post(workspace, key="step", replyTo=accepted["messageId"], stepContext=context)
        error(
            human.call("POST", uri, {**question, "stepContext": {**context, "revision": 2}}),
            400,
            "invalid_request",
        )
        status, asked = human.call("POST", uri, question)
        assert status == 201
        reply = {
            **post(workspace, key="step-reply", replyTo=asked["messageId"]),
            "intent": "send",
            "mentions": [],
        }
        error(
            guide.call("POST", uri, {**reply, "stepContext": {**context, "passage": "Changed"}}),
            400,
            "invalid_request",
        )
        status, answered = guide.call("POST", uri, reply)
        assert status == 201
        assert human.call("GET", f"{uri}/{answered['messageId']}")[1]["stepContext"] == context


def test_rejoined_member_gets_current_posts_without_revoked_parent_details(workspace):
    recipient = workspace.agents[0]
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        agent = client(service, recipient)
        human.negotiate()
        agent.negotiate()
        uri = "/v3/messages"
        _, parent = human.call("POST", uri, post(workspace, key="parent"))
        message_id = parent["messageId"]
        service.set_membership(recipient.endpoint_id, workspace.room_id, active=False)
        service.set_membership(recipient.endpoint_id, workspace.room_id, active=True)
        source = dict(kind="message", messageId=message_id, revision=1)
        inherited = dict(source=source, start=1, end=2, quote="🐈")
        _, answer = human.call(
            "POST", uri, post(workspace, key="linked", replyTo=message_id, sourceAnchor=inherited)
        )
        assert human.call("GET", f"{uri}/{answer['messageId']}")[1]["sourceAnchor"] == inherited
        error(agent.call("GET", f"{uri}/{message_id}"), 404, "not_found")
        _, projected = agent.call("GET", f"{uri}/{answer['messageId']}")
        assert "replyTo" not in projected and "sourceAnchor" not in projected
        # The page advances across the old epoch's position even when no item is returned.
        _, first_page = agent.call("GET", history(workspace) + "?limit=1")
        assert first_page["messages"] == [] and first_page["nextAfter"] == 1
        assert agent.call("GET", history(workspace) + "?after=1")[1]["messages"] == [projected]


def test_resource_authority_and_room_state_are_checked_on_each_request(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        agent = client(service, workspace.agents[0])
        human.negotiate()
        agent.negotiate()
        uri = "/v3/messages"
        room = f"/v3/rooms/{workspace.room_id}"
        assert human.call("GET", room)[1]["state"] == "open"
        _, accepted = human.call("POST", uri, post(workspace))
        for kind, resource in (
            ("room", workspace.room_id),
            ("topic", workspace.topic_id),
            ("message", accepted["messageId"]),
        ):
            route = f"/v3/resources/{kind}/{resource}/revision"
            assert agent.call("GET", route) == (
                200,
                {"kind": kind, "resourceId": resource, "revision": 1},
            )
        error(agent.call("GET", "/v3/resources/topic/other/revision"), 404, "not_found")
        error(agent.call("GET", "/v3/rooms/other"), 404, "not_found")
        error(agent.call("GET", "/v3/unknown"), 404, "not_found")
        error(agent.call("GET", room + "?unexpected=1"), 400, "invalid_request")
        error(agent.call("POST", uri, post(workspace, key="agent-cannot-ask")), 403, "forbidden")
        error(
            human.call("POST", uri, {**post(workspace, key="no-target"), "mentions": []}),
            403,
            "forbidden",
        )
        error(
            human.call(
                "POST", uri, {**post(workspace, key="foreign-target"), "mentions": ["missing"]}
            ),
            404,
            "not_found",
        )
        error(
            human.call(
                "PATCH",
                room,
                {"expectedVersion": 1, "changes": {"coordinatorEndpointId": "absent"}},
            ),
            404,
            "not_found",
        )
        assert (
            human.call("PATCH", room, {"expectedVersion": 1, "changes": {"state": "closed"}})[0]
            == 200
        )
        error(
            human.call("PATCH", room, {"expectedVersion": 1, "changes": {"state": "open"}}),
            409,
            "stale_version",
        )
        error(human.call("POST", uri, post(workspace, key="closed")), 403, "forbidden")
        error(
            human.call(
                "POST",
                "/v3/seen-receipts",
                {
                    "messageId": accepted["messageId"],
                    "revision": 2,
                    "evidence": "human-visible",
                },
            ),
            409,
            "stale_version",
        )
        error(agent.call("GET", inbox(workspace.agents[0]) + "&after=50"), 400, "invalid_cursor")


def test_event_resume_resync_and_rechecks_revoked_hint_subject(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        agent = client(service, workspace.agents[0])
        human.negotiate()
        agent.negotiate()
        _, accepted = human.call("POST", "/v3/messages", post(workspace))
        message = accepted["messageId"]
        assert (
            agent.call(
                "POST",
                "/v3/seen-receipts",
                {
                    "messageId": message,
                    "revision": 1,
                    "evidence": "agent-turn-consumed",
                },
            )[0]
            == 200
        )
        service.set_membership(workspace.agents[0].endpoint_id, workspace.room_id, active=False)
        events = f"/v3/events?consumerId={workspace.human.consumer_id}"
        error(
            human.call("GET", events + "&after=0", **{"Last-Event-ID": "1"}), 400, "invalid_request"
        )

        def hint(path, **headers):
            reader = client(service, workspace.human)
            reader.negotiate()
            reader.request("GET", path, headers=reader.headers(**headers))
            response = reader.getresponse()
            try:
                assert response.status == 200
                assert response.readline().startswith(b"id: ")
                assert response.readline() == b"event: hint\n"
                return json.loads(response.readline().removeprefix(b"data: "))
            finally:
                response.close()
                reader.close()

        assert hint(events, **{"Last-Event-ID": "0"})["kind"] == "resource-revision"
        assert hint(events)["kind"] == "resync"
        assert hint(events + "&after=999")["kind"] == "resync"


def test_invalid_wire_offers_and_payloads_do_not_mutate_workspace(workspace):
    with start_service(workspace) as service:
        human = client(service, workspace.human)
        error(
            human.call(
                "POST",
                "/v3/sessions",
                {
                    **_OFFER,
                    "supported": [
                        {"major": 3, "minMinor": 0, "maxMinor": 0},
                        {"major": 3, "minMinor": 1, "maxMinor": 2},
                    ],
                },
            ),
            400,
            "invalid_request",
        )
        human.negotiate()

        for payload in (
            {**post(workspace), "destination": {}},
            {**post(workspace), "destination": "sample-room"},
            {**post(workspace), "replyTo": "bad spaces"},
            {**post(workspace), "mentions": "agent-one"},
            {**post(workspace), "mentions": [workspace.agents[0].endpoint_id] * 2},
            {**post(workspace), "expectedVersion": 0.25},
            {**post(workspace), "expectedVersion": 9_007_199_254_740_992},
            {**post(workspace), "unexpected": True},
            {**post(workspace), "body": {"text": ""}},
        ):
            error(human.call("POST", "/v3/messages", payload), 400, "invalid_request")
        error(human.call("GET", history(workspace) + "?after=%FF"), 400, "invalid_request")
        error(human.call("GET", history(workspace) + "?after=-1"), 400, "invalid_request")
        error(
            human.call("GET", history(workspace) + "?after=99999999999999999"),
            400,
            "invalid_request",
        )
        error(human.call("GET", history(workspace) + "?limit=101"), 400, "invalid_request")
        assert human.call("GET", history(workspace))[1]["messages"] == []
        assert human.call("POST", "/v3/messages", post(workspace, expectedVersion=1.0))[0] == 201


def test_native_endpoint_only_accesses_its_own_direct_and_disconnect_fences_it(workspace):
    endpoint, conversation, topic = "native-agent", "native-direct", "native-topic"
    dest = {"kind": "direct", "conversationId": conversation, "topicId": topic}
    route = f"/v3/conversations/direct/{conversation}/topics/{topic}/messages"
    with start_service(workspace) as service:
        secret = service.ensure_direct_endpoint(endpoint, conversation, topic)
        assert service.ensure_direct_endpoint(endpoint, conversation, topic) == secret
        with closing(client(service, workspace.human)) as human:
            human.negotiate()
            status, original = human.call(
                "POST",
                "/v3/messages",
                {**post(workspace, "native-ask"), "destination": dest, "mentions": []},
            )
            assert status == 201
    with start_service(bootstrap_workspace(workspace.path)) as service:
        assert service.ensure_direct_endpoint(endpoint, conversation, topic) == secret
        with (
            closing(Client(service.socket_path, secret)) as agent,
            closing(client(service, workspace.human)) as human,
        ):
            assert agent.negotiate()["endpointId"] == endpoint
            human.negotiate()
            error(agent.call("GET", history(workspace)), 404, "not_found")
            status, _ = agent.call(
                "POST",
                "/v3/messages",
                {
                    **post(workspace, "native-answer"),
                    "destination": dest,
                    "mentions": [],
                    "intent": "send",
                    "replyTo": original["messageId"],
                },
            )
            assert status == 201
            status, page = human.call("GET", route)
            assert status == 200
            assert [row["senderEndpointId"] for row in page["messages"]] == [
                workspace.human.endpoint_id,
                endpoint,
            ]
            service.disconnect_direct_endpoint(endpoint, conversation)
            error(agent.call("GET", route), 401, "unauthorized")
            error(human.call("GET", route), 404, "not_found")


def test_nested_guide_post_replay_and_page_projections_match_contract(workspace):
    schemas = Path(__file__).resolve().parents[2] / "contracts" / "v3" / "schemas"

    def validate(name, response):
        schema = json.loads((schemas / f"{name}.json").read_text())
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(response)

    with start_service(workspace) as service:
        human = client(service, workspace.human)
        guide = client(service, workspace.agents[0])
        human.negotiate()
        guide.negotiate()
        uri = "/v3/messages"
        status, request = human.call("POST", uri, post(workspace, key="nested-guide-request"))
        assert status == 201
        source = dict(kind="message", messageId=request["messageId"], revision=1)
        anchor = dict(source=source, start=1, end=2, quote="🐈")
        grandchild = dict(stepId="grandchild", text="Check the detail.", anchor=anchor)
        child = dict(
            stepId="child",
            text="Review the supporting item.",
            anchor=anchor,
            children=[grandchild],
        )
        root = dict(stepId="root", text="Review the finding.", anchor=anchor, children=[child])
        second_root = dict(stepId="second-root", text="Review the next finding.", anchor=anchor)
        plan = dict(
            kind="start",
            answersMessageId=request["messageId"],
            mode="drill",
            guideEndpointId=workspace.agents[0].endpoint_id,
            planId="nested-plan",
            revision=1,
            source=source,
            steps=[root, second_root],
        )
        payload = post(workspace, key="nested-guide-start", replyTo=request["messageId"])
        payload.update(intent="send", mentions=[], body={"text": "A nested drill", "guided": plan})
        validate("message-post", payload)
        status, accepted = guide.call("POST", uri, payload)
        assert status == 201
        validate("message-accepted", accepted)
        assert guide.call("POST", uri, payload) == (200, accepted)

        status, message = human.call("GET", f"{uri}/{accepted['messageId']}")
        assert status == 200
        validate("message", message)
        assert message["body"]["guided"] == plan

        status, history_page = human.call("GET", history(workspace))
        assert status == 200
        validate("history-page", history_page)
        assert history_page["messages"][-1:] == [message]

        status, inbox_page = human.call("GET", inbox(workspace.human))
        assert status == 200
        validate("inbox-page", inbox_page)
        assert [entry["message"] for entry in inbox_page["entries"]] == [message]
