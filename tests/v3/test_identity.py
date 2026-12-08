"""Open registration, join codes, attestations, guest scope, standing trust and Away."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from test_kernel import Client, error
from test_kernel import workspace as workspace

from macpd import registry
from macpd.api import IncompatibleStoreError, bootstrap_workspace, session_routes, start_service
from macpd.identity import EVIDENCE_LIMIT, HOST_REF_LIMIT, JOIN_TTL
from macpd.store.wire import WireError
from macpd.store.workspace import connect

_CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "v3"
_ABSENT = object()


@dataclass
class FakeProvider:
    provider_id: str = "example.provider"
    label: str = "example-tool"
    verified: bool = True
    calls: list = field(default_factory=list)
    evidence: object = None
    meanwhile: object = None
    # The whole reply, sent as is when set.
    reply: object = _ABSENT

    def attest(self, request):
        self.calls.append(request)
        if self.meanwhile is not None:
            self.meanwhile()
        if self.reply is not _ABSENT:
            return self.reply
        evidence = self.evidence
        if evidence is None:
            evidence = {"session": request["endpoint"]["hostRef"]}
        return {"verified": self.verified, "evidence": evidence}


def _wire(code, call, *args, **kwargs):
    with pytest.raises(WireError) as raised:
        call(*args, **kwargs)
    assert raised.value.code == code


def _direct(registration, key, text="Hello", **extra):
    return dict(
        destination=dict(
            kind="direct",
            conversationId=registration.conversation_id,
            topicId=registration.topic_id,
        ),
        body={"text": text},
        intent="send",
        mentions=[],
        idempotencyKey=key,
        **extra,
    )


def _clock(service, offset=timedelta()):
    identity = service._store.identity
    start = identity.clock()
    identity.clock = lambda: start + offset
    return lambda later: setattr(identity, "clock", lambda: start + later)


def test_open_registration_gives_a_guest_address_token_and_code(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        # Labels and host references are opaque: nothing checks them against a list.
        first = service.register_endpoint(
            "some tool · 🐈", "Fix the build", host_ref="opaque:host/ref?1"
        )
        second = service.register_endpoint("some tool · 🐈", "Fix the build")
        assert first.endpoint_id != second.endpoint_id
        assert first.token != second.token and "token" not in repr(first)
        assert first.trust == second.trust == "guest"
        assert first.join is not None
        assert len(first.join.code) == 6 and first.join.code.isdigit()

        listed = service.join_requests(owner)["requests"]
        assert [(entry["endpointId"], entry["code"]) for entry in listed] == [
            (first.endpoint_id, first.join.code),
            (second.endpoint_id, second.join.code),
        ]
        assert listed[0]["label"] == "some tool · 🐈"
        assert listed[0]["title"] == "Fix the build"
        assert service.describe_endpoint(first.endpoint_id) == {
            "endpointId": first.endpoint_id,
            "label": "some tool · 🐈",
            "title": "Fix the build",
            "trust": "guest",
            "presence": "ready",
        }

        # The token is the identity: it opens a session, and talks to the owner.
        with closing(Client(service.socket_path, first.token)) as guest:
            guest.negotiate()
            status, accepted = guest.call("POST", "/v3/messages", _direct(first, "hello"))
            assert status == 201, accepted
            status, inbox = guest.call("GET", f"/v3/inbox?consumerId={first.consumer_id}")
            assert status == 200 and inbox["entries"] == []
        with closing(Client(service.socket_path, "not-a-token")) as stranger:
            error(stranger.call("POST", "/v3/sessions", {}), 401, "unauthorized")

        for label, title in (
            ("", "title"),
            ("   ", "title"),
            ("x" * 129, "title"),
            ("line\nbreak", "title"),
            ("label", ""),
            ("label", "\x1b[31m"),
        ):
            _wire("invalid_request", service.register_endpoint, label, title)
        # Registration enforces the identity/attest limit, counted in UTF-8 bytes.
        for host_ref in ("", "x" * (HOST_REF_LIMIT + 1), "é" * (HOST_REF_LIMIT // 2 + 1)):
            _wire("invalid_request", service.register_endpoint, "label", "title", host_ref=host_ref)
        assert service.register_endpoint("label", "title", host_ref="x" * HOST_REF_LIMIT).join


def test_reregistration_by_token_and_fork_recording(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        original = service.register_endpoint("tool", "Chat", host_ref="host-1")
        again = service.register_endpoint("tool", "Chat", host_ref="host-1", token=original.token)
        assert (again.endpoint_id, again.token, again.consumer_id) == (
            original.endpoint_id,
            original.token,
            original.consumer_id,
        )
        assert again.join == original.join

        # Without the old token the caller gets a new address, recorded as a possible fork.
        for token in (None, "wrong", workspace.human.token):
            fork = service.register_endpoint("tool", "Chat", host_ref="host-1", token=token)
            assert fork.endpoint_id != original.endpoint_id and fork.trust == "guest"
            # The registrant is not told the address it may be a fork of. The owner is.
            assert not hasattr(fork, "fork_of")
            assert service.describe_endpoint(fork.endpoint_id)["forkOf"] == original.endpoint_id
        requests = {
            entry["endpointId"]: entry for entry in service.join_requests(owner)["requests"]
        }
        assert requests[fork.endpoint_id]["forkOf"] == original.endpoint_id
        assert "forkOf" not in requests[original.endpoint_id]
        # A fork's token gives back the fork, never its parent.
        assert (
            service.register_endpoint(
                "tool", "Chat", host_ref="host-1", token=fork.token
            ).endpoint_id
            == fork.endpoint_id
        )


def test_owner_accepts_matching_code_and_may_replace_a_fork(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        original = service.register_endpoint("tool", "Chat", host_ref="host-1")
        fork = service.register_endpoint("tool", "Chat", host_ref="host-1")
        agent = workspace.agents[0].token

        _wire("forbidden", service.accept_join, agent, original.join.request_id, original.join.code)
        _wire(
            "forbidden",
            service.accept_join,
            original.token,
            original.join.request_id,
            original.join.code,
        )
        wrong = "000000" if original.join.code != "000000" else "111111"
        _wire("invalid_request", service.accept_join, owner, original.join.request_id, wrong)
        _wire("invalid_request", service.accept_join, owner, original.join.request_id, "12 34")
        _wire("not_found", service.accept_join, owner, "join-unknown", original.join.code)
        # Replacing only applies to a possible fork.
        _wire(
            "invalid_request",
            service.accept_join,
            owner,
            original.join.request_id,
            original.join.code,
            replace=True,
        )

        accepted = service.accept_join(owner, original.join.request_id, original.join.code)
        assert accepted["trust"] == "member" and accepted["attestedBy"] == "owner"
        _wire("not_found", service.accept_join, owner, original.join.request_id, original.join.code)
        again = service.register_endpoint("tool", "Chat", host_ref="host-1", token=original.token)
        assert again.trust == "member" and again.join is None

        replaced = service.accept_join(owner, fork.join.request_id, fork.join.code, replace=True)
        assert replaced["trust"] == "member" and replaced["forkOf"] == original.endpoint_id
        _wire("unauthorized", service._store.authenticate, original.token)
        assert service.describe_endpoint(original.endpoint_id)["presence"] == "closed"
        directory = service.directory(owner)["endpoints"]
        assert original.endpoint_id not in {entry["endpointId"] for entry in directory}
        assert service.join_requests(owner) == {"requests": []}
        # The retired endpoint is no longer live, so its host reference is free again.
        fresh = service.register_endpoint("tool", "Chat", host_ref="host-1")
        assert service.describe_endpoint(fresh.endpoint_id)["forkOf"] == fork.endpoint_id


def test_replace_retires_the_parent_without_handing_over_its_rooms(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        original = service.register_endpoint("tool", "Chat", host_ref="host-1")
        service.accept_join(owner, original.join.request_id, original.join.code)
        room = f"/v3/rooms/{workspace.room_id}"
        with closing(Client(service.socket_path, owner)) as as_owner:
            as_owner.negotiate()
            snapshot = as_owner.call("GET", room)[1]
            status, invited = as_owner.call(
                "POST",
                room + "/actions",
                dict(
                    action="invite",
                    idempotencyKey="invite-original",
                    expectedVersion=snapshot["revision"],
                    endpointId=original.endpoint_id,
                    brief="",
                ),
            )
            assert status == 200, invited
            fork = service.register_endpoint("tool", "Chat", host_ref="host-1")
            service.accept_join(owner, fork.join.request_id, fork.join.code, replace=True)
            members = {
                item["endpointId"]
                for item in as_owner.call("GET", room + "/coordination")[1]["members"]
            }
        # The fork inherits nothing. The retired endpoint stays listed, as after a revoke,
        # until the owner removes it from the room.
        assert original.endpoint_id in members and fork.endpoint_id not in members
        assert service.describe_endpoint(original.endpoint_id)["presence"] == "closed"
        _wire("unauthorized", service._store.authenticate, original.token)


def test_join_codes_expire_and_reregistration_issues_a_new_one(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        advance = _clock(service)
        guest = service.register_endpoint("tool", "Chat", host_ref="host-1")
        advance(JOIN_TTL)
        assert service.join_requests(owner) == {"requests": []}
        _wire("not_found", service.accept_join, owner, guest.join.request_id, guest.join.code)
        _wire("not_found", service.accept_join, owner, guest.join.request_id, guest.join.code)
        renewed = service.register_endpoint("tool", "Chat", host_ref="host-1", token=guest.token)
        assert renewed.endpoint_id == guest.endpoint_id
        assert renewed.join.request_id != guest.join.request_id
        assert [entry["requestId"] for entry in service.join_requests(owner)["requests"]] == [
            renewed.join.request_id
        ]
        # A guest stays useful after its code expires: it can still talk to the owner.
        assert service.describe_endpoint(guest.endpoint_id)["trust"] == "guest"
        state = service._store.row(
            "SELECT state, code FROM join_requests WHERE id = ?", guest.join.request_id
        )
        assert tuple(state) == ("expired", None)


def test_guest_without_host_ref_renews_by_token_after_expiry(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        advance = _clock(service)
        guest = service.register_endpoint("tool", "Chat")
        advance(JOIN_TTL)
        assert service.join_requests(owner) == {"requests": []}
        renewed = service.register_endpoint("tool", "Chat", token=guest.token)
        assert (renewed.endpoint_id, renewed.consumer_id) == (guest.endpoint_id, guest.consumer_id)
        assert renewed.join.request_id != guest.join.request_id
        accepted = service.accept_join(owner, renewed.join.request_id, renewed.join.code)
        assert accepted["trust"] == "member"
        # The token of an endpoint that did not register never renews it.
        for token in (owner, workspace.agents[0].token, "wrong"):
            other = service.register_endpoint("tool", "Chat", token=token)
            assert other.endpoint_id not in {
                guest.endpoint_id,
                workspace.human.endpoint_id,
                workspace.agents[0].endpoint_id,
            }


def test_provider_attestation_verifies_and_is_recorded(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        guest = service.register_endpoint("self-chosen", "Chat", host_ref="host-1")
        provider = FakeProvider()
        assert service.attest_endpoint(guest.endpoint_id, provider)
        assert provider.calls == [
            {
                "endpoint": {
                    "address": guest.endpoint_id,
                    "label": "self-chosen",
                    "title": "Chat",
                    "hostRef": "host-1",
                }
            }
        ]
        described = service.describe_endpoint(guest.endpoint_id)
        # The label is the one in the provider's manifest.
        assert (described["trust"], described["attestedBy"], described["label"]) == (
            "verified",
            "example.provider",
            "example-tool",
        )
        records = service._store.identity.attestations(guest.endpoint_id)
        assert [(item["attester"], item["evidence"]) for item in records] == [
            ("example.provider", {"session": "host-1"})
        ]
        assert service.join_requests(owner) == {"requests": []}

        # Another provider cannot take over a verified endpoint.
        assert not service.attest_endpoint(guest.endpoint_id, FakeProvider("other.provider"))
        assert service.describe_endpoint(guest.endpoint_id)["attestedBy"] == "example.provider"

        refused = service.register_endpoint("tool", "Chat", host_ref="host-2")
        assert not service.attest_endpoint(refused.endpoint_id, FakeProvider(verified=False))
        assert service.describe_endpoint(refused.endpoint_id)["trust"] == "guest"
        no_host = service.register_endpoint("tool", "Chat")
        silent = FakeProvider()
        assert not service.attest_endpoint(no_host.endpoint_id, silent) and silent.calls == []
        assert not service.attest_endpoint(workspace.human.endpoint_id, silent)
        with pytest.raises(WireError):
            service.attest_endpoint(refused.endpoint_id, FakeProvider("owner"))
        assert service.describe_endpoint(refused.endpoint_id)["trust"] == "guest"


def test_attestation_waits_for_the_fork_prompt(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        original = service.register_endpoint("tool", "Chat", host_ref="host-1")
        fork = service.register_endpoint("tool", "Chat", host_ref="host-1")
        provider = FakeProvider()
        assert not service.attest_endpoint(fork.endpoint_id, provider) and provider.calls == []
        assert service.describe_endpoint(fork.endpoint_id)["trust"] == "guest"
        pending = {entry["endpointId"]: entry for entry in service.join_requests(owner)["requests"]}
        assert pending[fork.endpoint_id]["forkOf"] == original.endpoint_id
        # The parent is not a fork, so it may be attested.
        assert service.attest_endpoint(original.endpoint_id, provider)
        assert not service.attest_endpoint(fork.endpoint_id, provider)

        # Once the owner has answered the fork prompt, the endpoint may be attested.
        service.accept_join(owner, fork.join.request_id, fork.join.code)
        assert service.attest_endpoint(fork.endpoint_id, provider)
        assert service.describe_endpoint(fork.endpoint_id)["trust"] == "verified"


def test_attestation_refuses_bad_evidence_and_changes_meanwhile(workspace):
    with start_service(workspace) as service:
        store = service._store
        guest = service.register_endpoint("tool", "Chat", host_ref="host-1")

        def retitle():
            with store.condition, store.write():
                store.run("UPDATE endpoints SET title = 'Other' WHERE id = ?", guest.endpoint_id)

        for provider in (
            FakeProvider(evidence={"x": "x" * EVIDENCE_LIMIT}),
            FakeProvider(evidence={"x": {1, 2}}),
            # A verified answer must carry an evidence object.
            FakeProvider(evidence="x"),
            FakeProvider(evidence=[]),
            FakeProvider(reply={"verified": True}),
            FakeProvider(reply={"verified": True, "evidence": None}),
            FakeProvider(meanwhile=retitle),
        ):
            assert not service.attest_endpoint(guest.endpoint_id, provider)
            assert len(provider.calls) == 1
        assert service.describe_endpoint(guest.endpoint_id)["trust"] == "guest"
        assert store.identity.attestations(guest.endpoint_id) == []
        assert service.attest_endpoint(guest.endpoint_id, FakeProvider(evidence={"x": "x" * 100}))


def test_attestation_follows_the_process_contract(workspace):
    schemas = {
        name: Draft202012Validator(
            json.loads((_CONTRACTS / "schemas" / "process" / f"{name}.json").read_text())
        )
        for name in ("identity-attest-request", "identity-attest-response")
    }
    fixtures = [
        case
        for case in json.loads((_CONTRACTS / "process-fixtures.json").read_text())
        if case["schema"] == "process/identity-attest-response"
    ]
    assert fixtures
    with start_service(workspace) as service:
        # The request the core sends, at the longest host reference registration allows.
        for host_ref in ("host:session:42", "x" * HOST_REF_LIMIT, "é" * (HOST_REF_LIMIT // 2)):
            guest = service.register_endpoint("example-cli", "Review helper", host_ref=host_ref)
            provider = FakeProvider(verified=False)
            assert not service.attest_endpoint(guest.endpoint_id, provider)
            envelope = {"jsonrpc": "2.0", "id": 3, "method": "identity/attest"}
            schemas["identity-attest-request"].validate({**envelope, "params": provider.calls[0]})
        # The core verifies on exactly the replies the contract calls verified.
        for case in fixtures:
            guest = service.register_endpoint(
                "example-cli", "Review helper", host_ref=f"fixture:{case['name']}"
            )
            reply = case["value"]["result"]
            assert schemas["identity-attest-response"].is_valid(case["value"]) is case["valid"]
            expected = case["valid"] and reply["verified"]
            assert service.attest_endpoint(guest.endpoint_id, FakeProvider(reply=reply)) is expected
            if expected:
                records = service._store.identity.attestations(guest.endpoint_id)
                assert [item["evidence"] for item in records] == [reply["evidence"]]


def test_sessions_the_core_starts_are_verified_at_birth(workspace):
    with start_service(workspace) as service:
        store = service._store
        actor = store.authenticate(workspace.human.token)
        with store.condition:
            provider = registry.provider("macp.claude-code")
            receipt = session_routes._reserve(store, actor, "start-1", "digest", provider)
            described = store.identity.describe(receipt["endpoint"])
            records = store.identity.attestations(receipt["endpoint"])
        assert (described["trust"], described["attestedBy"]) == ("verified", "macp.claude-code")
        assert described["label"] == "claude-code"
        assert [(item["attester"], item["evidence"]) for item in records] == [
            ("macp.claude-code", {"origin": "started"})
        ]


def test_guest_scope_on_directory_and_unprompted_sends(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        guest = service.register_endpoint("tool", "Chat")
        member = workspace.agents[0]

        _wire("forbidden", service.directory, guest.token)
        entries = {
            entry["endpointId"]: entry for entry in service.directory(member.token)["endpoints"]
        }
        assert entries[workspace.human.endpoint_id]["trust"] == "owner"
        assert entries[member.endpoint_id] == {
            "endpointId": member.endpoint_id,
            "label": member.endpoint_id,
            "title": "",
            "trust": "member",
            "presence": "ready",
            "attestedBy": "owner",
        }
        assert entries[guest.endpoint_id]["trust"] == "guest"
        assert "hostRef" not in entries[guest.endpoint_id]
        assert service.directory(owner) == service.directory(member.token)

        # A direct with another agent: the guest may answer but not start.
        service.add_direct(
            "guest-peer", "guest-peer-topic", (guest.endpoint_id, member.endpoint_id)
        )
        peer_dest = dict(kind="direct", conversationId="guest-peer", topicId="guest-peer-topic")
        with (
            closing(Client(service.socket_path, guest.token)) as as_guest,
            closing(Client(service.socket_path, member.token)) as as_member,
            closing(Client(service.socket_path, owner)) as as_owner,
        ):
            for client in (as_guest, as_member, as_owner):
                client.negotiate()
            unprompted = {**_direct(guest, "peer-1"), "destination": peer_dest}
            error(as_guest.call("POST", "/v3/messages", unprompted), 403, "forbidden")
            status, prompt = as_member.call(
                "POST", "/v3/messages", {**_direct(guest, "ask-guest"), "destination": peer_dest}
            )
            assert status == 201, prompt
            answer = {**unprompted, "idempotencyKey": "peer-2", "replyTo": prompt["messageId"]}
            status, answered = as_guest.call("POST", "/v3/messages", answer)
            assert status == 201, answered
            own_reply = {**unprompted, "idempotencyKey": "peer-3", "replyTo": answered["messageId"]}
            error(as_guest.call("POST", "/v3/messages", own_reply), 403, "forbidden")

            # Rooms it is added to are open to it.
            room = f"/v3/rooms/{workspace.room_id}"
            status, snapshot = as_owner.call("GET", room)
            status, invited = as_owner.call(
                "POST",
                room + "/actions",
                dict(
                    action="invite",
                    idempotencyKey="invite-guest",
                    expectedVersion=snapshot["revision"],
                    endpointId=guest.endpoint_id,
                    brief="",
                ),
            )
            assert status == 200, invited
            in_room = dict(
                destination=dict(
                    kind="room", conversationId=workspace.room_id, topicId=workspace.topic_id
                ),
                body={"text": "Hello room"},
                intent="send",
                mentions=[],
                idempotencyKey="room-1",
            )
            status, posted = as_guest.call("POST", "/v3/messages", in_room)
            assert status == 201, posted
            members = as_guest.call("GET", room + "/coordination")[1]["members"]
            kinds = {item["endpointId"]: item["kind"] for item in members}
            assert kinds[guest.endpoint_id] == "agent"
            assert kinds[workspace.human.endpoint_id] == "human"


def test_standing_trust_accepts_new_endpoints_with_that_label(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        _wire(
            "forbidden", service.set_standing_trust, workspace.agents[0].token, "tool", enabled=True
        )
        assert service.set_standing_trust(owner, "tool", enabled=True) == {"labels": ["tool"]}
        assert service.set_standing_trust(owner, "tool", enabled=True) == {"labels": ["tool"]}
        trusted = service.register_endpoint("tool", "Chat", host_ref="host-1")
        assert (trusted.trust, trusted.join) == ("member", None)
        assert service.describe_endpoint(trusted.endpoint_id)["attestedBy"] == "owner"
        # Labels match exactly, and a possible fork still asks the owner.
        assert service.register_endpoint("Tool", "Chat").trust == "guest"
        fork = service.register_endpoint("tool", "Chat", host_ref="host-1")
        assert fork.trust == "guest" and fork.join is not None
        assert service.set_standing_trust(owner, "tool", enabled=False) == {"labels": []}
        assert service.register_endpoint("tool", "Chat").trust == "guest"


def test_away_presence(workspace):
    with start_service(workspace) as service:
        owner = workspace.human.token
        guest = service.register_endpoint("tool", "Chat", host_ref="host-1")
        service.set_presence(guest.endpoint_id, "away")
        assert service.describe_endpoint(guest.endpoint_id)["presence"] == "away"
        assert (
            service.register_endpoint(
                "tool", "Chat", host_ref="host-1", token=guest.token
            ).endpoint_id
            == guest.endpoint_id
        )
        assert service.describe_endpoint(guest.endpoint_id)["presence"] == "ready"
        _wire("invalid_request", service.set_presence, guest.endpoint_id, "closed")
        _wire("not_found", service.set_presence, "ep-unknown", "away")

        # A session that is gone shows its endpoint as Away.
        store = service._store
        actor = store.authenticate(owner)
        with store.condition:
            provider = registry.provider("macp.claude-code")
            receipt = session_routes._reserve(store, actor, "start-1", "digest", provider)
            with store.write():
                store.run(
                    """INSERT INTO sessions(id, connector, adapter, kind, endpoint, conversation,
                           name, folder, profile, permissions, state, state_at, created, owner)
                       VALUES (?, 'c', 'a', 'managed', ?, ?, 'n', '/', 'neutral', 'ask', 'ready',
                               't', 't', ?)""",
                    receipt["session"],
                    receipt["endpoint"],
                    receipt["conversation"],
                    actor.endpoint_id,
                )
        assert service.describe_endpoint(receipt["endpoint"])["presence"] == "ready"
        for state, presence in (("working", "working"), ("lost", "away"), ("stopped", "away")):
            with store.condition, store.write():
                store.run("UPDATE sessions SET state = ? WHERE id = ?", state, receipt["session"])
            assert service.describe_endpoint(receipt["endpoint"])["presence"] == presence
        listed = {entry["endpointId"] for entry in service.directory(owner)["endpoints"]}
        assert receipt["endpoint"] in listed
        with store.condition, store.write():
            store.run("UPDATE sessions SET state = 'closed' WHERE id = ?", receipt["session"])
        assert service.describe_endpoint(receipt["endpoint"])["presence"] == "closed"
        listed = {entry["endpointId"] for entry in service.directory(owner)["endpoints"]}
        assert receipt["endpoint"] not in listed


def test_store_from_before_open_registration_is_rejected(tmp_path):
    home = tmp_path / "workspace"
    bootstrap_workspace(home)
    with closing(sqlite3.connect(Path(home) / "messages.db")) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("ALTER TABLE endpoints RENAME COLUMN trust TO kind")
        db.commit()
    with pytest.raises(IncompatibleStoreError):
        connect(home)
