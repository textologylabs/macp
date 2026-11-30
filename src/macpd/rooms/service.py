"""Transactional room authority, membership, request and wake policy."""

from __future__ import annotations

import hashlib
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

from macpd.store.wire import WireError, encode, forbidden, invalid, missing, stale, utc_now

if TYPE_CHECKING:
    from macpd.store.kernel import Object, Principal, Store

_REQUEST_ROWS = """
SELECT d.*, m.sender, m.serial, m.topic, t.conversation, c.kind AS conversation_kind,
       o.epoch, o.state, json_extract(m.payload, '$.committedAt') AS created,
       json_extract(m.payload, '$.dueAt') AS due,
       EXISTS(SELECT 1 FROM membership AS p JOIN credential_grants AS credential ON credential.endpoint = p.endpoint
              WHERE credential.verifier IS NOT NULL AND p.conversation = t.conversation
              AND p.endpoint = o.recipient AND p.active = 1 AND p.epoch = o.epoch)
           AS recipient_available
FROM request_details AS d JOIN obligations AS o USING(message, recipient)
JOIN messages AS m ON m.id = d.message JOIN topics AS t ON t.id = m.topic
JOIN conversations AS c ON c.id = t.conversation
"""


class RoomService:
    def __init__(self, store: Store):
        self.store = store

    def scoped_grant(self, endpoint: str, room: str, epoch: int) -> bool:
        return (
            self.store.row(
                """SELECT 1 FROM room_membership_epochs
               WHERE room = ? AND endpoint = ? AND epoch = ? AND scoped_grant = 1
                 AND left_at IS NULL""",
                room,
                endpoint,
                epoch,
            )
            is not None
        )

    def allowed_consumer(self, consumer: sqlite3.Row, conversation: str, epoch: int) -> bool:
        if consumer["scope"] in (None, conversation):
            return True
        return consumer["scope"] == consumer["endpoint_scope"] and self.scoped_grant(
            consumer["endpoint"], conversation, epoch
        )

    def members(self, room: str) -> list[sqlite3.Row]:
        return self.store.rows(
            """SELECT m.*, e.kind, e.addressed_only OR COALESCE(g.scoped_grant, 0) AS addressed_only,
                      e.guided, COALESCE(g.brief, '') AS brief
               FROM membership AS m JOIN endpoints AS e ON e.id = m.endpoint
               LEFT JOIN room_membership_epochs AS g
                 ON g.room = m.conversation AND g.endpoint = m.endpoint AND g.epoch = m.epoch
               WHERE m.conversation = ? AND m.active = 1
                 AND (e.scope IS NULL OR e.scope = m.conversation OR g.scoped_grant = 1)
               ORDER BY m.since, g.rowid, m.endpoint""",
            room,
        )

    def room_row(self, room: str) -> sqlite3.Row:
        record = self.store.row(
            """SELECT c.*, COALESCE(p.term, 1) AS term, COALESCE(p.wake_limit, 0) AS wake_limit,
                      COALESCE(p.wake_used, 0) AS wake_used
               FROM conversations AS c LEFT JOIN room_policy AS p ON p.room = c.id
               WHERE c.kind = 'room' AND c.id = ?""",
            room,
        )
        if record is None:
            raise missing()
        return record

    def snapshot(self, principal: Principal, room_id: str) -> Object:
        room = self.room_row(room_id)
        membership = self.store.access(principal, room_id)
        coordinator = room["coordinator"]
        requests = self.store.rows(
            _REQUEST_ROWS
            + """ WHERE t.conversation = ? AND m.serial >= ?
               ORDER BY (o.state = 'pending') DESC, m.serial DESC, d.id LIMIT 200""",
            room_id,
            membership["since"],
        )
        topics = self.store.rows(
            """SELECT t.id, t.revision, COALESCE(n.name, CASE t.id WHEN 'general' THEN 'General'
                      ELSE t.id END) AS name FROM topics AS t LEFT JOIN room_topic_names AS n
               ON n.topic = t.id WHERE t.conversation = ? ORDER BY t.rowid""",
            room_id,
        )
        return dict(
            roomId=room_id,
            revision=room["revision"],
            roomVersion=room["revision"],
            name=room["name"],
            coordinatorEndpointId=coordinator,
            coordinatorTerm=room["term"],
            state=room["state"],
            members=[
                dict(
                    endpointId=member["endpoint"],
                    kind=member["kind"],
                    brief=member["brief"],
                    epoch=member["epoch"],
                    role="coordinator" if member["endpoint"] == coordinator else "member",
                )
                for member in self.members(room_id)
            ],
            topics=[
                dict(topicId=topic["id"], name=topic["name"], revision=topic["revision"])
                for topic in topics
            ],
            requests=[
                self.request_fact(principal, request)
                for request in requests
                if self.fork_visible(request["message"], membership["since"])
            ],
            wakeBudget=dict(
                limit=room["wake_limit"], remaining=max(0, room["wake_limit"] - room["wake_used"])
            ),
        )

    def personal_requests(self, principal: Principal) -> Object:
        rows = self.store.rows(
            _REQUEST_ROWS
            + """ JOIN membership AS own ON own.conversation = t.conversation
              AND own.endpoint = ? AND own.active = 1 AND m.serial >= own.since
              AND ((m.sender = own.endpoint AND d.requester_epoch = own.epoch)
                OR (o.recipient = own.endpoint AND o.epoch = own.epoch))
              LEFT JOIN room_membership_epochs AS g ON g.room = own.conversation
                AND g.endpoint = own.endpoint AND g.epoch = own.epoch
              WHERE (? IS NULL OR t.conversation = ? OR g.scoped_grant = 1)
              ORDER BY (o.state = 'pending') DESC, m.serial DESC, d.id LIMIT 200""",
            principal.endpoint_id,
            principal.scope,
            principal.scope,
        )
        return dict(
            requests=[
                self.request_fact(principal, row)
                for row in rows
                if self.fork_visible(
                    row["message"], self.store.access(principal, row["conversation"])["since"]
                )
            ]
        )

    def request_fact(self, principal: Principal, row: sqlite3.Row) -> Object:
        fact = dict(
            requestId=row["id"],
            messageId=row["message"],
            topicId=row["topic"],
            conversationId=row["conversation"],
            conversationKind=row["conversation_kind"],
            requesterEndpointId=row["sender"],
            recipientEndpointId=row["recipient"],
            recipientAvailable=bool(row["recipient_available"]),
            state="open" if row["state"] == "pending" else row["state"],
            createdAt=row["created"],
            dueAt=row["due"],
            overdue=row["state"] == "pending" and row["due"] is not None and row["due"] < utc_now(),
            reason=row["reason"],
            resolvedAt=row["resolved"],
            resolutionMessageId=row["resolution_message"],
            parentRequestId=row["parent_request"],
        )
        wake = self.store.row("SELECT state, started FROM room_wakes WHERE request = ?", row["id"])
        if wake is not None:
            fact.update(wakeState=wake["state"], wakeAttemptedAt=wake["started"])
        evidence = self.store.rows(
            """SELECT actor, kind, text, occurred FROM request_evidence WHERE request = ?
               ORDER BY serial DESC LIMIT 25""",
            row["id"],
        )
        fact["evidence"] = [
            dict(
                actorEndpointId=e["actor"], kind=e["kind"], text=e["text"], occurredAt=e["occurred"]
            )
            for e in reversed(evidence)
        ]
        if row["parent_request"] is not None:
            parent = self.request_by_id(row["parent_request"])
            try:
                self.store.message_row(principal, parent["message"])
            except WireError:
                fact["parentRequestId"] = None
        return fact

    def request_by_id(self, request: str) -> sqlite3.Row:
        row = self.store.row(_REQUEST_ROWS + " WHERE d.id = ?", request)
        if row is None:
            raise missing()
        return row

    def request_for_delivery(self, endpoint: str, message: str, epoch: int) -> str | None:
        request = self.store.row(
            """SELECT d.id FROM request_details AS d JOIN obligations AS o USING(message, recipient)
               WHERE d.message = ? AND d.recipient = ? AND o.epoch = ?""",
            message,
            endpoint,
            epoch,
        )
        return str(request["id"]) if request is not None else None

    def _check_version(self, room: sqlite3.Row, version: int) -> None:
        if version != room["revision"]:
            raise stale(room["revision"])

    def action(self, principal: Principal, room_id: str, payload: Object) -> Object:
        action = payload["action"]
        if action == "consumeWake":
            return self.consume_wake(principal, room_id, payload["requestId"], payload["epoch"])
        digest = hashlib.sha256(encode(payload, sort_keys=True)).hexdigest()
        with self.store.write():
            room = self.room_row(room_id)
            recovering = action == "recover"
            if recovering and principal.endpoint_id != self.store.workspace.human.endpoint_id:
                raise forbidden()
            membership = None if recovering else self.store.access(principal, room_id)
            epoch = membership["epoch"] if membership is not None else 0
            replay = self.store.row(
                "SELECT room, epoch, digest FROM room_actions WHERE actor = ? AND key = ?",
                principal.endpoint_id,
                payload["idempotencyKey"],
            )
            if replay is not None:
                if replay["room"] != room_id or replay["digest"] != digest:
                    raise WireError(409, "idempotency_conflict", "This key has already been used.")
                if replay["epoch"] != epoch:
                    raise missing()
            else:
                self._check_version(room, payload["expectedVersion"])
                if action in {"decline", "cancel", "ack", "progress"}:
                    assert membership is not None
                    self._request_action(principal, room_id, membership, payload)
                else:
                    if not recovering and room["coordinator"] != principal.endpoint_id:
                        raise forbidden()
                    self._management_action(principal, room, payload)
                    self._change_room(room_id)
                self.store.run(
                    "INSERT INTO room_actions(actor, key, room, epoch, digest) VALUES (?, ?, ?, ?, ?)",
                    principal.endpoint_id,
                    payload["idempotencyKey"],
                    room_id,
                    epoch,
                    digest,
                )
        if recovering:
            try:
                self.store.access(principal, room_id)
            except WireError:
                # Recovery authority does not confer access to the room's messages or roster.
                return {"recovered": True, "roomId": room_id}
        return self.snapshot(principal, room_id)

    def patch(self, principal: Principal, room_id: str, payload: Object) -> Object:
        with self.store.write():
            room = self.room_row(room_id)
            self.store.access(principal, room_id)
            self._check_version(room, payload["expectedVersion"])
            if room["coordinator"] != principal.endpoint_id:
                raise forbidden()
            changes = payload["changes"]
            if "coordinatorEndpointId" in changes:
                self._transfer(principal, room, changes["coordinatorEndpointId"])
            if "state" in changes:
                self._set_state(room_id, changes["state"])
            if "name" in changes:
                self.store.run(
                    "UPDATE conversations SET name = ? WHERE id = ?", changes["name"], room_id
                )
            self.store.audit(principal.endpoint_id, "room-patch", room_id)
            self._change_room(room_id)
        return self.store.room(principal, room_id)

    def _management_action(self, principal: Principal, room: sqlite3.Row, payload: Object) -> None:
        room_id, action = room["id"], payload["action"]
        if room["state"] in {"closed", "archived"} and action not in {"recover", "remove"}:
            raise forbidden()
        match action:
            case "invite":
                self._invite(
                    principal.endpoint_id, room_id, payload["endpointId"], payload["brief"]
                )
            case "remove":
                self._remove(principal.endpoint_id, room, payload["endpointId"])
            case "transfer":
                self._transfer(principal, room, payload["endpointId"])
            case "recover":
                if payload["confirmRoomId"] != room_id or not payload["reason"].strip():
                    raise invalid()
                self._transfer(principal, room, payload["endpointId"], payload["reason"])
            case "createTopic" | "renameTopic":
                self._rename_topic(room_id, payload)
            case "pause" | "resume" | "close":
                if action == "resume" and room["state"] != "paused":
                    raise forbidden()
                states = {"pause": "paused", "resume": "open", "close": "closed"}
                self._set_state(room_id, states[action])
            case "setWakeBudget":
                if payload["limit"] < room["wake_limit"]:
                    self._cancel_wakes(room_id)
                self.store.run(
                    """INSERT INTO room_policy(room, wake_limit) VALUES (?, ?)
                       ON CONFLICT(room) DO UPDATE SET wake_limit = excluded.wake_limit""",
                    room_id,
                    payload["limit"],
                )
            case _:
                raise invalid()
        self.store.audit(principal.endpoint_id, "room-" + action, room_id)

    def _transfer(
        self, principal: Principal, room: sqlite3.Row, replacement: str, reason: str | None = None
    ) -> None:
        room_id = room["id"]
        if replacement not in {member["endpoint"] for member in self.members(room_id)}:
            raise missing()
        if replacement == room["coordinator"]:
            return
        term = room["term"] + 1
        self.store.run(
            "UPDATE conversations SET coordinator = ? WHERE id = ?", replacement, room_id
        )
        self.store.run(
            """INSERT INTO room_policy(room, term) VALUES (?, ?)
               ON CONFLICT(room) DO UPDATE SET term = excluded.term""",
            room_id,
            term,
        )
        self.store.run(
            "INSERT INTO room_authority_audit VALUES (?, ?, ?, ?, ?, ?, ?)",
            room_id,
            term,
            principal.endpoint_id,
            room["coordinator"],
            replacement,
            reason,
            utc_now(),
        )
        self._cancel_wakes(room_id)

    def _rename_topic(self, room_id: str, payload: Object) -> None:
        name = payload["name"].strip()
        if not name:
            raise invalid()
        if payload["action"] == "createTopic":
            topic = uuid4().hex
            self.store.run("INSERT INTO topics(id, conversation) VALUES (?, ?)", topic, room_id)
        else:
            topic = payload["topicId"]
            if (
                self.store.row(
                    "SELECT 1 FROM topics WHERE id = ? AND conversation = ?", topic, room_id
                )
                is None
            ):
                raise missing()
            self.store.run("UPDATE topics SET revision = revision + 1 WHERE id = ?", topic)
        self.store.run(
            """INSERT INTO room_topic_names VALUES (?, ?)
               ON CONFLICT(topic) DO UPDATE SET name = excluded.name""",
            topic,
            name,
        )

    def _set_state(self, room_id: str, state: str) -> None:
        self.store.run("UPDATE conversations SET state = ? WHERE id = ?", state, room_id)
        if state != "open":
            self.store.run(
                """UPDATE optional_slots SET state = 'invalidated' WHERE state = 'open'
                   AND topic IN (SELECT id FROM topics WHERE conversation = ?)""",
                room_id,
            )
            self._cancel_wakes(room_id)

    def _change_room(self, room_id: str) -> None:
        self.store.run("UPDATE conversations SET revision = revision + 1 WHERE id = ?", room_id)
        for peer in self.members(room_id):
            self.store.emit(peer["endpoint"], "resource-revision", room_id, epoch=peer["epoch"])

    def set_membership(self, endpoint: str, room_id: str, active: bool) -> None:
        """Retain the trusted membership operation used by existing workspaces."""
        with self.store.write():
            room = self.room_row(room_id)
            member = self.store.row(
                "SELECT active, epoch FROM membership WHERE conversation = ? AND endpoint = ?",
                room_id,
                endpoint,
            )
            if member is None:
                raise missing()
            if member["active"] == active:
                return
            if active:
                details = self.store.row(
                    "SELECT brief, scoped_grant FROM room_membership_epochs WHERE room = ? AND endpoint = ? AND epoch = ?",
                    room_id,
                    endpoint,
                    member["epoch"],
                )
                self._join(
                    room_id,
                    endpoint,
                    details["brief"] if details else "",
                    bool(details and details["scoped_grant"]),
                )
                self.store.audit(None, "member-joined", endpoint)
            else:
                self._remove(None, room, endpoint)
            self._change_room(room_id)

    def _boundary(self) -> int:
        row = self.store.row("SELECT COALESCE(MAX(serial), 0) + 1 AS since FROM messages")
        assert row is not None
        return int(row["since"])

    def _invite(self, actor: str, room_id: str, endpoint: str, brief: str) -> None:
        target = self.store.row(
            """SELECT e.scope FROM endpoints AS e JOIN credential_grants AS g ON e.id = g.endpoint
               WHERE e.id = ? AND g.verifier IS NOT NULL""",
            endpoint,
        )
        if target is None:
            raise missing()
        if self.store.member(endpoint, room_id) is not None:
            raise WireError(409, "already_member", "This endpoint already belongs to the room.")
        self._join(room_id, endpoint, brief, target["scope"] not in (None, room_id))
        self.store.audit(actor, "member-joined", endpoint)

    def _join(self, room_id: str, endpoint: str, brief: str, scoped_grant: bool) -> None:
        boundary = self._boundary()
        self.store.run(
            """INSERT INTO membership(conversation, endpoint, epoch, since, active, manage)
               VALUES (?, ?, 1, ?, 1, 0) ON CONFLICT(conversation, endpoint) DO UPDATE SET
                 epoch = epoch + 1, since = excluded.since, active = 1, manage = 0""",
            room_id,
            endpoint,
            boundary,
        )
        member = self.store.member(endpoint, room_id)
        assert member is not None
        self.store.run(
            "INSERT INTO room_membership_epochs(room, endpoint, epoch, joined, brief, scoped_grant) VALUES (?, ?, ?, ?, ?, ?)",
            room_id,
            endpoint,
            member["epoch"],
            boundary,
            brief,
            scoped_grant,
        )

    def _remove(self, actor: str | None, room: sqlite3.Row, endpoint: str) -> None:
        room_id = room["id"]
        if endpoint == room["coordinator"]:
            raise forbidden()
        member = self.store.member(endpoint, room_id)
        if member is None:
            raise missing()
        self.store.run(
            "UPDATE membership SET active = 0, manage = 0 WHERE conversation = ? AND endpoint = ?",
            room_id,
            endpoint,
        )
        self.store.run(
            "UPDATE room_membership_epochs SET left_at = ? WHERE room = ? AND endpoint = ? AND epoch = ?",
            self._boundary(),
            room_id,
            endpoint,
            member["epoch"],
        )
        self._cancel_wakes(room_id, endpoint)
        self.store.audit(actor, "member-revoked", endpoint)

    def _cancel_wakes(self, room: str, endpoint: str | None = None) -> None:
        self.store.run(
            """UPDATE room_wakes SET state = 'suppressed' WHERE room = ? AND state = 'queued'
                  AND (? IS NULL OR endpoint = ?)""",
            room,
            endpoint,
            endpoint,
        )

    def consume_wake(self, principal: Principal, room: str, request_id: str, epoch: int) -> Object:
        with self.store.write():
            member = self.store.access(principal, room)
            request = self.request_by_id(request_id)
            if request["conversation"] != room or request["recipient"] != principal.endpoint_id:
                raise missing()
            self.store.message_row(principal, request["message"])
            grant = self.store.row(
                """SELECT 1 FROM room_wakes AS w JOIN conversations AS c ON c.id = w.room
                   WHERE w.request = ? AND w.epoch = ? AND w.state = 'queued' AND c.state = 'open'""",
                request_id,
                epoch,
            )
            if grant is None or request["state"] != "pending" or member["epoch"] != epoch:
                raise WireError(
                    409, "wake_unavailable", "The request has no available wake permit."
                )
            self.store.run(
                # Issuing the permit does not attest that a native turn actually ran.
                "UPDATE room_wakes SET state = 'unknown', started = ? WHERE request = ?",
                utc_now(),
                request_id,
            )
        return dict(requestId=request_id, epoch=epoch, granted=True)

    def personal_action(self, principal: Principal, request_id: str, payload: Object) -> Object:
        digest = hashlib.sha256(encode(payload, sort_keys=True)).hexdigest()
        with self.store.write():
            request = self.request_by_id(request_id)
            if principal.endpoint_id not in {request["sender"], request["recipient"]}:
                raise missing()
            member = self.store.access(principal, request["conversation"])
            self.store.message_row(principal, request["message"])
            replay = self.store.row(
                "SELECT request, epoch, digest FROM request_actions WHERE actor = ? AND key = ?",
                principal.endpoint_id,
                payload["idempotencyKey"],
            )
            if replay is None:
                self._request_action(
                    principal, request["conversation"], member, {**payload, "requestId": request_id}
                )
                self.store.run(
                    "INSERT INTO request_actions VALUES (?, ?, ?, ?, ?)",
                    principal.endpoint_id,
                    payload["idempotencyKey"],
                    request_id,
                    member["epoch"],
                    digest,
                )
            elif replay["request"] != request_id or replay["digest"] != digest:
                raise WireError(409, "idempotency_conflict", "This key has already been used.")
            elif replay["epoch"] != member["epoch"]:
                raise missing()
        return self.request_fact(principal, self.request_by_id(request_id))

    def _request_action(
        self, principal: Principal, room: str, member: sqlite3.Row, payload: Object
    ) -> None:
        request = self.request_by_id(payload["requestId"])
        if request["conversation"] != room:
            raise missing()
        self.store.message_row(principal, request["message"])
        action = payload["action"]
        self.check_request_actor(principal, member, request, requester=action == "cancel")
        reason = payload.get("reason")
        if action in {"decline", "cancel"}:
            self.resolve(
                request, {"decline": "declined", "cancel": "cancelled"}[action], reason=reason
            )
        else:
            self.store.run(
                "INSERT INTO request_evidence(request, actor, kind, text, occurred) VALUES (?, ?, ?, ?, ?)",
                request["id"],
                principal.endpoint_id,
                action,
                reason,
                utc_now(),
            )
        for peer in {request["sender"], request["recipient"]}:
            if (current := self.store.member(peer, room)) is not None:
                self.store.emit(
                    peer, "resource-revision", room, request["message"], current["epoch"]
                )

    def check_request_actor(
        self,
        principal: Principal,
        member: sqlite3.Row,
        request: sqlite3.Row,
        *,
        requester: bool,
        open_only: bool = True,
    ) -> None:
        actor = request["sender"] if requester else request["recipient"]
        epoch = request["requester_epoch"] if requester else request["epoch"]
        if principal.endpoint_id != actor or member["epoch"] != epoch:
            raise forbidden()
        if open_only and request["state"] != "pending":
            raise WireError(409, "request_resolved", "The request is already resolved.")

    def resolve(
        self,
        request: sqlite3.Row,
        state: str,
        message: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.store.run(
            "UPDATE obligations SET state = ? WHERE message = ? AND recipient = ?",
            state,
            request["message"],
            request["recipient"],
        )
        self.store.run(
            "UPDATE request_details SET resolution_message = ?, reason = ?, resolved = ? WHERE id = ?",
            message,
            reason,
            utc_now(),
            request["id"],
        )
        self.store.run(
            "UPDATE room_wakes SET state = 'suppressed' WHERE request = ? AND state = 'queued'",
            request["id"],
        )

    def add_request(
        self,
        message: str,
        topic: sqlite3.Row,
        requester: sqlite3.Row,
        recipient: sqlite3.Row,
        parent: str | None,
        *,
        wake: bool,
    ) -> None:
        request_id = uuid4().hex
        endpoint, epoch = recipient["endpoint"], recipient["epoch"]
        self.store.run(
            "INSERT INTO obligations(message, recipient, epoch) VALUES (?, ?, ?)",
            message,
            endpoint,
            epoch,
        )
        self.store.run(
            """INSERT INTO request_details(id, message, recipient, requester_epoch, parent_request)
               VALUES (?, ?, ?, ?, ?)""",
            request_id,
            message,
            endpoint,
            requester["epoch"],
            parent,
        )
        if wake and recipient["kind"] == "agent" and topic["state"] == "open":
            room = self.room_row(topic["conversation"])
            if room["wake_used"] < room["wake_limit"]:
                self.store.run(
                    "UPDATE room_policy SET wake_used = wake_used + 1 WHERE room = ?", room["id"]
                )
                self.store.run(
                    "INSERT INTO room_wakes(request, room, endpoint, epoch, state) VALUES (?, ?, ?, ?, 'queued')",
                    request_id,
                    room["id"],
                    endpoint,
                    epoch,
                )

    def reply_request(
        self,
        principal: Principal,
        member: sqlite3.Row,
        topic: sqlite3.Row,
        payload: Object,
        parent: Object,
    ) -> sqlite3.Row | None:
        if request_id := payload.get("requestId"):
            request = self.request_by_id(request_id)
            if request["topic"] != topic["id"]:
                raise missing()
            self.store.message_row(principal, request["message"])
            action = payload.get("requestAction")
            valid_parent = {request["message"]}
            if action == "followUp" and request["resolution_message"] is not None:
                valid_parent.add(request["resolution_message"])
            if parent.get("messageId") not in valid_parent:
                raise invalid()
            self.check_request_actor(
                principal,
                member,
                request,
                requester=action in {"redirect", "followUp"},
                open_only=action != "followUp",
            )
            return request
        if parent and payload["intent"] == "ask":
            return self.store.row(
                _REQUEST_ROWS
                + " WHERE d.resolution_message = ? AND m.sender = ? AND d.requester_epoch = ?",
                parent["messageId"],
                principal.endpoint_id,
                member["epoch"],
            )
        if parent:
            return self.store.row(
                _REQUEST_ROWS
                + " WHERE d.message = ? AND d.recipient = ? AND o.epoch = ? AND o.state = 'pending'",
                parent["messageId"],
                principal.endpoint_id,
                member["epoch"],
            )
        return None

    def advance_optional(
        self,
        principal: Principal,
        topic: sqlite3.Row,
        payload: Object,
        parent: Object,
        message: str,
    ) -> None:
        if topic["kind"] != "room":
            return
        if principal.kind == "human":
            self.store.run(
                "UPDATE optional_slots SET state = 'invalidated' WHERE topic = ? AND state = 'open'",
                topic["id"],
            )
            if not payload["mentions"] and payload["intent"] == "send" and topic["state"] == "open":
                self.store.run(
                    "INSERT INTO optional_slots VALUES (?, ?, 'open', NULL)", message, topic["id"]
                )
        elif parent:
            slot = self.store.row(
                "SELECT state FROM optional_slots WHERE message = ?", parent["messageId"]
            )
            if slot is not None or payload.get("volunteer"):
                if (
                    slot is None
                    or slot["state"] != "open"
                    or payload["intent"] != "send"
                    or payload.get("requestId")
                ):
                    raise WireError(
                        409,
                        "optional_turn_unavailable",
                        "The optional turn is no longer available.",
                    )
                self.store.run(
                    "UPDATE optional_slots SET state = 'answered', answer = ? WHERE message = ?",
                    message,
                    parent["messageId"],
                )

    def save_fork(
        self,
        message: str,
        parent: str | None,
        anchor: Object | None,
        step_sources: tuple[Object, ...],
        *,
        coordinated: bool,
    ) -> None:
        inherited = (
            parent is not None
            and self.store.row(
                "SELECT 1 FROM room_fork_sources WHERE message = ?",
                parent,
            )
            is not None
        )
        if inherited:
            self.store.run(
                """INSERT INTO room_fork_sources(message, source_topic, source_id, revision, kind)
                   SELECT ?, source_topic, source_id, revision, kind FROM room_fork_sources WHERE message = ?""",
                message,
                parent,
            )
        sources = step_sources
        if anchor is not None and (coordinated or inherited):
            sources += (anchor["source"],)
        for source in sources:
            source_id = source["messageId"] if source["kind"] == "message" else source["sourceId"]
            self.store.run(
                """INSERT OR IGNORE INTO room_fork_sources(message, source_topic, source_id, revision, kind)
                   SELECT ?, topic, ?, ?, ? FROM messages WHERE id = ?""",
                message,
                source_id,
                str(source["revision"]),
                source["kind"],
                message,
            )
            if source["kind"] == "message":
                self.store.run(
                    """INSERT OR IGNORE INTO room_fork_sources(message, source_topic, source_id, revision, kind)
                       SELECT ?, source_topic, source_id, revision, kind FROM room_fork_sources WHERE message = ?""",
                    message,
                    source_id,
                )

    def fork_visible(self, message: str, since: int) -> bool:
        return (
            self.store.row(
                """SELECT 1 FROM room_fork_sources AS f WHERE f.message = ? AND (
                   (f.kind = 'message' AND NOT EXISTS(SELECT 1 FROM messages AS source
                        WHERE source.id = f.source_id AND source.topic = f.source_topic AND source.serial >= ?
                          AND CAST(json_extract(source.payload, '$.revision') AS TEXT) = f.revision))
                   OR (f.kind = 'external' AND NOT EXISTS(SELECT 1 FROM external_sources AS e
                        WHERE e.topic = f.source_topic AND e.id = f.source_id AND e.revision = f.revision AND e.active = 1))
               ) LIMIT 1""",
                message,
                since,
            )
            is None
        )
