"""Serial writer and the authoritative workspace projections."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeAlias, cast
from uuid import uuid4

from macpd.guides import guide_steps
from macpd.identity import GUEST, OWNER, Identity
from macpd.rooms.service import RoomService

from .wire import (
    MAX_PAGE,
    WireError,
    cursor_error,
    encode,
    forbidden,
    identifier,
    invalid,
    missing,
    stale,
    unauthorized,
    unsupported,
    utc_now,
)
from .workspace import Workspace, connect, load_credentials, save_credentials, verifier

Object: TypeAlias = dict[str, Any]
Fault: TypeAlias = Callable[[str], None]
EVENT_RETENTION = 1024


def _guide_steps(guide: Object) -> tuple[Object, ...]:
    try:
        return guide_steps(guide["steps"], mode=guide["mode"])
    except ValueError as error:
        raise invalid() from error


@dataclass(frozen=True)
class Principal:
    endpoint_id: str
    trust: str
    scope: str | None
    leases: dict[str, str] | None = None

    @property
    def owner(self) -> bool:
        return self.trust == OWNER

    @property
    def guest(self) -> bool:
        return self.trust == GUEST

    @property
    def role(self) -> str:
        """The wire role: the owner is the human, every other endpoint an agent."""
        return "human" if self.owner else "agent"


class Store:
    def __init__(self, workspace: Workspace, fault: Fault | None):
        self.database = connect(workspace.path)
        self.workspace = workspace
        self.rooms = RoomService(self)
        self.identity = Identity(self)
        self.fault = fault
        self.condition = threading.Condition()
        self.cursor_key = secrets.token_bytes(32)
        self.closed = False

    def row(self, query: str, *values: object) -> sqlite3.Row | None:
        return cast(sqlite3.Row | None, self.database.execute(query, values).fetchone())

    def rows(self, query: str, *values: object) -> list[sqlite3.Row]:
        return self.database.execute(query, values).fetchall()

    def run(self, query: str, *values: object) -> None:
        self.database.execute(query, values)

    @contextmanager
    def write(self) -> Iterator[None]:
        self.run("BEGIN IMMEDIATE")
        try:
            yield
            self.database.commit()
        except BaseException:
            self.database.rollback()
            raise
        self.condition.notify_all()

    def inject(self, phase: str) -> None:
        if self.fault is not None:
            self.fault(phase)

    def authenticate(self, token: str) -> Principal:
        # Never expose endpoint IDs from a client payload or credential lookup failure.
        if not token or not token.isascii() or len(token) > 128:
            raise unauthorized()
        row = self.row(
            """SELECT e.id, e.trust, e.scope FROM credential_grants AS g
               JOIN endpoints AS e ON e.id = g.endpoint WHERE g.verifier = ?""",
            verifier(token),
        )
        if row is None:
            raise unauthorized()
        return Principal(row["id"], row["trust"], row["scope"])

    def principal(self, endpoint: str) -> Principal | None:
        """Load an endpoint's authority for trusted core code acting on its behalf."""
        row = self.row("SELECT trust, scope FROM endpoints WHERE id = ?", endpoint)
        return None if row is None else Principal(endpoint, row["trust"], row["scope"])

    def consumer_leases(self, principal: Principal) -> dict[str, str]:
        return dict(
            (row["id"], row["lease"])
            for row in self.rows(
                "SELECT id, lease FROM consumers WHERE endpoint = ? ORDER BY id",
                principal.endpoint_id,
            )
        )

    def consumer(self, principal: Principal, consumer_id: str) -> sqlite3.Row:
        row = self.row(
            """SELECT c.*, e.scope AS endpoint_scope FROM consumers AS c JOIN endpoints AS e
               ON e.id = c.endpoint WHERE c.id = ? AND c.endpoint = ?""",
            consumer_id,
            principal.endpoint_id,
        )
        if row is None or principal.leases is None or consumer_id not in principal.leases:
            raise missing()
        if row["lease"] != principal.leases[consumer_id]:
            raise unauthorized()
        return row

    def member(self, endpoint: str, conversation: str) -> sqlite3.Row | None:
        return self.row(
            "SELECT * FROM membership WHERE endpoint = ? AND conversation = ? AND active = 1",
            endpoint,
            conversation,
        )

    def access(self, principal: Principal, conversation: str) -> sqlite3.Row:
        member = self.member(principal.endpoint_id, conversation)
        if member is None or (
            principal.scope not in (None, conversation)
            and not self.rooms.scoped_grant(principal.endpoint_id, conversation, member["epoch"])
        ):
            raise missing()
        return member

    def destination(self, principal: Principal, dest: Object) -> tuple[sqlite3.Row, sqlite3.Row]:
        topic = self.row(
            """SELECT topics.*, c.kind, c.state, c.coordinator, c.revision AS room_revision
               FROM topics JOIN conversations AS c ON c.id = topics.conversation
               WHERE topics.id = ? AND c.id = ? AND c.kind = ?""",
            dest["topicId"],
            dest["conversationId"],
            dest["kind"],
        )
        if topic is None:
            raise missing()
        return topic, self.access(principal, topic["conversation"])

    def message_row(self, principal: Principal, message_id: str) -> sqlite3.Row:
        row = self.row(
            """SELECT messages.*, topics.conversation FROM messages
               JOIN topics ON topics.id = messages.topic WHERE messages.id = ?""",
            message_id,
        )
        if row is None:
            raise missing()
        member = self.access(principal, row["conversation"])
        if row["serial"] < member["since"] or not self.rooms.fork_visible(
            row["id"], member["since"]
        ):
            raise missing()
        return row

    def checked_source(self, principal: Principal, topic: str, source: Object) -> str:
        if source["kind"] == "external":
            external = self.row(
                """SELECT e.text, t.conversation FROM external_sources AS e
                   JOIN topics AS t ON t.id = e.topic
                   WHERE e.topic = ? AND e.id = ? AND e.revision = ? AND e.active = 1""",
                topic,
                source["sourceId"],
                source["revision"],
            )
            if external is None:
                raise missing()
            self.access(principal, external["conversation"])
            return str(external["text"])
        row = self.message_row(principal, source["messageId"])
        if row["topic"] != topic:
            raise missing()
        message: Object = json.loads(row["payload"])
        if message["revision"] != source["revision"]:
            raise missing()
        return str(message["body"]["text"])

    def checked_anchor(self, principal: Principal, topic: str, anchor: Object) -> None:
        text = self.checked_source(principal, topic, anchor["source"])
        start, end = anchor["start"], anchor["end"]
        if not 0 <= start < end <= len(text) or text[start:end] != anchor["quote"]:
            raise invalid()

    def present(self, principal: Principal, row: sqlite3.Row) -> Object:
        message: Object = json.loads(row["payload"])
        message.pop("dueAt", None)  # The deadline is projected by the request ledger.
        try:
            if "replyTo" in message:
                self.message_row(principal, message["replyTo"])
        except WireError:
            del message["replyTo"]
            message.pop("stepContext", None)
        try:
            if "sourceAnchor" in message:
                self.checked_anchor(principal, row["topic"], message["sourceAnchor"])
        except WireError:
            del message["sourceAnchor"]
        try:
            if guided := message["body"].get("guided"):
                self.checked_source(principal, row["topic"], guided["source"])
                if guided["kind"] == "start":
                    self.message_row(principal, guided["answersMessageId"])
                for step in _guide_steps(guided):
                    if "anchor" in step:
                        self.checked_anchor(principal, row["topic"], step["anchor"])
        except WireError:
            del message["body"]["guided"]
        return message

    def external_preview(
        self, principal: Principal, message_id: str, source_id: str, revision: str
    ) -> Object:
        row = self.message_row(principal, message_id)
        message = self.present(principal, row)
        references = []
        if anchor := message.get("sourceAnchor"):
            references.append(anchor["source"])
        if guide := message["body"].get("guided"):
            references.append(guide["source"])
            references.extend(
                step["anchor"]["source"] for step in _guide_steps(guide) if "anchor" in step
            )
        for source in references:
            if (
                source.get("kind") == "external"
                and source["sourceId"] == source_id
                and source["revision"] == revision
            ):
                text = self.checked_source(principal, row["topic"], source)
                limit = 32 * 1024
                return dict(
                    sourceId=source_id,
                    revision=revision,
                    text=text[:limit],
                    truncated=len(text) > limit,
                )
        raise missing()

    def _check_guided(
        self, principal: Principal, topic: sqlite3.Row, payload: Object, parent: Object
    ) -> tuple[Object, ...]:
        if guide := payload["body"].get("guided"):
            if guide["guideEndpointId"] != principal.endpoint_id:
                raise forbidden()
            if guide["kind"] == "start":
                if parent.get("messageId") != guide["answersMessageId"]:
                    raise invalid()
                author = self.row(
                    "SELECT trust FROM endpoints WHERE id = ?", parent["senderEndpointId"]
                )
                request = self.row(
                    """SELECT o.epoch FROM obligations AS o WHERE message = ? AND recipient = ?""",
                    parent["messageId"],
                    principal.endpoint_id,
                )
                member = self.access(principal, topic["conversation"])
                if (
                    author is None
                    or author["trust"] != OWNER
                    or request is None
                    or request["epoch"] != member["epoch"]
                ):
                    raise forbidden()
            self.checked_source(principal, topic["id"], guide["source"])
            for step in _guide_steps(guide):
                if "anchor" in step:
                    self.checked_anchor(principal, topic["id"], step["anchor"])
        if context := payload.get("stepContext", parent.get("stepContext")):
            branch = parent
            while (plan := branch.get("body", {}).get("guided")) is None:
                previous = branch.get("replyTo")
                if not previous or branch.get("stepContext") != context:
                    raise invalid()
                branch = json.loads(self.message_row(principal, previous)["payload"])
            if plan["planId"] != context["planId"] or plan["revision"] != context["revision"]:
                raise invalid()
            context_step = next(
                (step for step in _guide_steps(plan) if step["stepId"] == context["stepId"]), None
            )
            if context_step is None or context_step["text"] != context["passage"]:
                raise invalid()
            self.checked_source(principal, topic["id"], plan["source"])
            references = [
                plan["source"],
                dict(kind="message", messageId=branch["messageId"], revision=branch["revision"]),
            ]
            if "anchor" in context_step:
                self.checked_anchor(principal, topic["id"], context_step["anchor"])
                references.append(context_step["anchor"]["source"])
            return tuple(references)
        return ()

    def _resolve_anchor(
        self, principal: Principal, topic: str, payload: Object, parent: Object
    ) -> Object | None:
        supplied: Object | None = payload.get("sourceAnchor")
        inherited: Object | None = parent.get("sourceAnchor")
        if supplied is None:
            if inherited is not None:
                try:
                    self.checked_anchor(principal, topic, inherited)
                except WireError:
                    if inherited["source"]["kind"] == "external":
                        raise
                    return None
            return inherited
        source = supplied["source"]
        parent_sentence = (
            source["kind"] == "message"
            and source["messageId"] == parent.get("messageId")
            and source["revision"] == parent.get("revision")
        )
        if (
            inherited is not None
            and not parent_sentence
            and _anchor_identity(supplied) != _anchor_identity(inherited)
        ):
            raise invalid()
        self.checked_anchor(principal, topic, supplied)
        return supplied

    def post(
        self, principal: Principal, payload: Object, capabilities: frozenset[str]
    ) -> tuple[int, Object]:
        with self.write():
            status, receipt = self._post_in_transaction(principal, payload, capabilities)
            if status == 200:
                return status, receipt
            self.inject("before_commit")
        self.inject("after_commit")
        return status, receipt

    def _post_in_transaction(
        self, principal: Principal, payload: Object, capabilities: frozenset[str]
    ) -> tuple[int, Object]:
        key = payload["idempotencyKey"]
        fields = {name: value for name, value in payload.items() if name != "idempotencyKey"}
        digest = hashlib.sha256(encode(fields, sort_keys=True)).hexdigest()
        topic, member = self.destination(principal, payload["destination"])
        existing = self.row(
            "SELECT digest, receipt FROM messages WHERE sender = ? AND key = ?",
            principal.endpoint_id,
            key,
        )
        if existing is not None:
            receipt: Object = json.loads(existing["receipt"])
            committed = self.message_row(principal, receipt["messageId"])
            if committed["topic"] != topic["id"] or existing["digest"] != digest:
                raise WireError(409, "idempotency_conflict", "This key has already been used.")
            return 200, receipt
        return 201, self._post_new(principal, topic, member, payload, fields, digest, capabilities)

    def _post_new(
        self,
        principal: Principal,
        topic: sqlite3.Row,
        member: sqlite3.Row,
        payload: Object,
        fields: Object,
        digest: str,
        capabilities: frozenset[str],
    ) -> Object:
        conversation = topic["conversation"]
        room = topic["kind"] == "room"
        expected = payload.get("expectedVersion")
        request_action = payload.get("requestAction")
        volunteer = payload.get("volunteer", False)
        asking = payload["intent"] == "ask"
        if not room and (expected is not None or volunteer):
            raise invalid()
        if topic["state"] not in {"open", "paused"}:
            raise forbidden()
        if expected is not None and expected != topic["room_revision"]:
            raise stale(topic["room_revision"])
        if (
            room
            and expected is None
            and (
                principal.scope not in (None, conversation)
                or (
                    asking and not principal.owner and topic["coordinator"] == principal.endpoint_id
                )
            )
        ):
            raise stale(topic["room_revision"])
        if (
            asking
            and room
            and not principal.owner
            and topic["coordinator"] != principal.endpoint_id
            and request_action != "clarify"
        ):
            raise forbidden()
        if request_action is not None and (not asking or "requestId" not in payload):
            raise invalid()
        if request_action is None and asking and "requestId" in payload:
            raise invalid()
        if due := payload.get("dueAt"):
            if not asking:
                raise invalid()
            try:
                datetime.fromisoformat(due.replace("Z", "+00:00"))
            except ValueError as error:
                raise invalid() from error
        if volunteer and (principal.owner or "replyTo" not in payload):
            raise invalid()

        mentions = set(payload["mentions"])
        members = self.rooms.members(conversation)
        if not mentions.issubset({peer["endpoint"] for peer in members}):
            raise missing()
        peers = [peer for peer in members if peer["endpoint"] != principal.endpoint_id]
        targets = {
            peer["endpoint"]
            for peer in peers
            if asking and (not room or peer["endpoint"] in mentions)
        }
        if asking and not targets:
            raise forbidden()

        parent: Object = {}
        if parent_id := payload.get("replyTo"):
            parent_row = self.message_row(principal, parent_id)
            if parent_row["topic"] != topic["id"]:
                raise missing()
            parent = json.loads(parent_row["payload"])
        if (
            principal.guest
            and not room
            and any(peer["trust"] != OWNER for peer in peers)
            and parent.get("senderEndpointId") not in {peer["endpoint"] for peer in peers}
        ):
            # A guest talks to the owner and in rooms. Elsewhere it may only answer.
            raise forbidden()
        request = self.rooms.reply_request(principal, member, topic, payload, parent)
        if request_action == "clarify" and (request is None or targets != {request["sender"]}):
            raise invalid()
        if request_action == "redirect" and (
            request is None or len(targets) != 1 or request["recipient"] in targets
        ):
            raise invalid()
        if topic["state"] == "paused" and (asking or (not principal.owner and request is None)):
            raise forbidden()

        guided = "guided" in payload["body"] or "stepContext" in payload
        anchor = self._resolve_anchor(principal, topic["id"], payload, parent)
        if guided:
            if "guided-conversation" not in capabilities:
                raise unsupported()
            if any(peer["endpoint"] in targets and not peer["guided"] for peer in peers):
                raise unsupported()
        step_sources = (
            self._check_guided(principal, topic, payload, parent)
            if guided or "stepContext" in parent
            else ()
        )
        position = topic["position"] + 1
        receipt = dict(
            messageId=uuid4().hex, revision=1, topicPosition=position, committedAt=utc_now()
        )
        message = {**fields, **receipt, "senderEndpointId": principal.endpoint_id}
        for control in ("expectedVersion", "requestId", "requestAction", "volunteer"):
            message.pop(control, None)
        if anchor is not None:
            message["sourceAnchor"] = anchor
        if "stepContext" not in message and "stepContext" in parent:
            message["stepContext"] = parent["stepContext"]
        message_id = receipt["messageId"]
        self.run("UPDATE topics SET position = ? WHERE id = ?", position, topic["id"])
        self.run(
            """INSERT INTO messages(id, topic, position, sender, key, digest, payload, receipt, parent)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            message_id,
            topic["id"],
            position,
            principal.endpoint_id,
            payload["idempotencyKey"],
            digest,
            encode(message),
            encode(receipt),
            parent.get("messageId"),
        )
        external_fork = (
            anchor is not None
            and anchor["source"]["kind"] == "external"
            and (not room or bool(parent))
        )
        optional_answer = self.rooms.advance_optional(principal, topic, payload, parent, message_id)
        self.rooms.save_fork(
            message_id,
            parent,
            anchor,
            step_sources,
            coordinated=expected is not None or external_fork,
            protect_parent=room
            and (expected is not None or request is not None or optional_answer),
        )
        if request is not None and (not asking or request_action == "redirect"):
            self.rooms.resolve(
                request, "cancelled" if request_action == "redirect" else "answered", message_id
            )
        for peer in peers:
            endpoint, epoch = peer["endpoint"], peer["epoch"]
            visible = self.rooms.fork_visible(message_id, peer["since"])
            if not visible and endpoint in targets:
                raise missing()
            if endpoint in targets:
                self.rooms.add_request(
                    message_id,
                    topic,
                    member,
                    peer,
                    request["id"] if request is not None else None,
                    wake=room and request_action != "clarify",
                )
            elif not visible or (room and peer["addressed_only"]):
                continue
            self.run(
                "INSERT INTO inbox(endpoint, position, id, message, epoch) VALUES (?, ?, ?, ?, ?)",
                endpoint,
                self.inbox_water(endpoint) + 1,
                uuid4().hex,
                message_id,
                epoch,
            )
            self.emit(endpoint, "inbox", conversation, message_id, epoch)
        return receipt

    def history(
        self, principal: Principal, dest: Object, after: int, through: int | None, limit: int
    ) -> Object:
        topic, member = self.destination(principal, dest)
        latest = self.row(
            "SELECT COALESCE(MAX(position), 0) AS high FROM messages WHERE topic = ? AND serial >= ?",
            topic["id"],
            member["since"],
        )
        assert latest is not None
        high = latest["high"] if through is None else through
        if after > high or high > latest["high"]:
            raise cursor_error()
        page: Object = dict(destination=dest, highWater=high, nextAfter=after, messages=[])
        size = len(encode(page)) + 16  # Reserve space for the growing cursor and separators.
        for row in self.rows(
            """SELECT * FROM messages WHERE topic = ? AND position > ? AND position <= ?
               ORDER BY position LIMIT ?""",
            topic["id"],
            after,
            high,
            limit,
        ):
            if row["serial"] >= member["since"] and self.rooms.fork_visible(
                row["id"], member["since"]
            ):
                message = self.present(principal, row)
                size += len(encode(message)) + 1
                if size > MAX_PAGE:
                    break
                page["messages"].append(message)
            page["nextAfter"] = row["position"]
        return page

    def inbox_water(self, endpoint: str) -> int:
        row = self.row(
            "SELECT COALESCE(MAX(position), 0) AS high FROM inbox WHERE endpoint = ?", endpoint
        )
        assert row is not None
        return int(row["high"])

    def inbox_rows(
        self, consumer: sqlite3.Row, after: int, through: int, limit: int
    ) -> list[sqlite3.Row]:
        return self.rows(
            """SELECT i.position AS inbox_position, i.id AS delivery, i.epoch,
                      m.*, t.conversation, c.kind AS conversation_kind
               FROM inbox AS i JOIN messages AS m ON m.id = i.message
               JOIN topics AS t ON t.id = m.topic JOIN conversations AS c ON c.id = t.conversation
               WHERE i.endpoint = ? AND i.position > ? AND i.position <= ?
               ORDER BY i.position LIMIT ?""",
            consumer["endpoint"],
            after,
            through,
            limit,
        )

    def entitled(self, consumer: sqlite3.Row, row: sqlite3.Row) -> bool:
        member = self.member(consumer["endpoint"], row["conversation"])
        return (
            member is not None
            and member["epoch"] == row["epoch"]
            and row["serial"] >= member["since"]
            and self.rooms.allowed_consumer(consumer, row["conversation"], member["epoch"])
            and self.rooms.fork_visible(row["id"], member["since"])
        )

    def inbox(
        self, principal: Principal, consumer_id: str, after: int | None, limit: int
    ) -> Object:
        consumer = self.consumer(principal, consumer_id)
        start = consumer["confirmed"] if after is None else after
        high = self.inbox_water(principal.endpoint_id)
        if start > high:
            raise cursor_error()
        page: Object = dict(
            consumerId=consumer_id,
            confirmedThrough=consumer["confirmed"],
            highWater=high,
            nextAfter=start,
            entries=[],
        )
        size = len(encode(page)) + 16
        proven = []
        for row in self.inbox_rows(consumer, start, high, limit):
            position = row["inbox_position"]
            if self.entitled(consumer, row):
                entry = dict(
                    deliveryId=row["delivery"],
                    position=position,
                    message=self.present(principal, row),
                )
                if row["conversation_kind"] == "room":
                    request = self.rooms.request_for_delivery(
                        principal.endpoint_id, row["id"], row["epoch"]
                    )
                    if request is not None:
                        entry.update(requestId=request, membershipEpoch=row["epoch"])
                size += len(encode(entry)) + 1
                if size > MAX_PAGE:
                    break
                page["entries"].append(entry)
                if position > consumer["confirmed"]:
                    proven.append((consumer_id, position, consumer["lease"]))
            page["nextAfter"] = position
        if proven:
            with self.write():
                self.database.executemany(
                    """INSERT INTO collected VALUES (?, ?, ?) ON CONFLICT(consumer, position)
                       DO UPDATE SET lease=excluded.lease""",
                    proven,
                )
        return page

    def delivery_receipt(self, principal: Principal, consumer_id: str, through: int) -> Object:
        consumer = self.consumer(principal, consumer_id)
        confirmed = consumer["confirmed"]
        if through > self.inbox_water(principal.endpoint_id):
            raise _gap()
        if through > confirmed:
            with self.write():
                while confirmed < through:
                    rows = self.inbox_rows(consumer, confirmed, through, 100)
                    if not rows:
                        raise _gap()
                    for row in rows:
                        position = row["inbox_position"]
                        if (
                            self.entitled(consumer, row)
                            and self.row(
                                "SELECT 1 FROM collected WHERE consumer = ? AND position = ? AND lease = ?",
                                consumer_id,
                                position,
                                consumer["lease"],
                            )
                            is None
                        ):
                            raise _gap()
                        confirmed = position
                self.run("UPDATE consumers SET confirmed = ? WHERE id = ?", confirmed, consumer_id)
                self.run(
                    "DELETE FROM collected WHERE consumer = ? AND position <= ?",
                    consumer_id,
                    confirmed,
                )
        return dict(consumerId=consumer_id, confirmedThrough=confirmed)

    def emit(
        self,
        endpoint: str,
        kind: str,
        conversation: str,
        message: str | None = None,
        epoch: int | None = None,
        *,
        subject: str | None = None,
        subject_epoch: int | None = None,
    ) -> None:
        for consumer in self.rows(
            """SELECT c.*, e.scope AS endpoint_scope FROM consumers AS c
               JOIN endpoints AS e ON e.id = c.endpoint WHERE c.endpoint = ?""",
            endpoint,
        ):
            if not self.rooms.allowed_consumer(consumer, conversation, epoch or 0):
                continue
            cursor = consumer["event_position"] + 1
            self.run("UPDATE consumers SET event_position = ? WHERE id = ?", cursor, consumer["id"])
            self.run(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                consumer["id"],
                cursor,
                kind,
                message,
                epoch,
                conversation,
                subject,
                subject_epoch,
            )
            self.run(
                "DELETE FROM events WHERE consumer = ? AND cursor <= ?",
                consumer["id"],
                cursor - EVENT_RETENTION,
            )

    def event_rows(self, consumer_id: str, after: int, high: int) -> list[sqlite3.Row]:
        return self.rows(
            "SELECT * FROM events WHERE consumer = ? AND cursor > ? AND cursor <= ? ORDER BY cursor LIMIT 129",
            consumer_id,
            after,
            high,
        )

    def event_entitled(self, principal: Principal, event: sqlite3.Row) -> bool:
        try:
            member = self.access(principal, event["conversation"])
            if member["epoch"] != event["epoch"]:
                return False
            if event["message"] is not None:
                self.message_row(principal, event["message"])
            if event["subject"] is not None:
                subject = self.member(event["subject"], event["conversation"])
                if subject is None or subject["epoch"] != event["subject_epoch"]:
                    return False
        except WireError:
            return False
        return True

    def room(self, principal: Principal, room_id: str) -> Object:
        room = self.row("SELECT * FROM conversations WHERE id = ? AND kind = 'room'", room_id)
        if room is None:
            raise missing()
        self.access(principal, room_id)
        return dict(
            roomId=room_id,
            revision=room["revision"],
            name=room["name"],
            coordinatorEndpointId=room["coordinator"],
            state=room["state"],
        )

    def patch_room(self, principal: Principal, room_id: str, payload: Object) -> Object:
        return self.rooms.patch(principal, room_id, payload)

    def revision(self, principal: Principal, kind: str, resource: str) -> Object:
        if kind == "room":
            revision = self.room(principal, resource)["revision"]
        elif kind == "message":
            row = self.message_row(principal, resource)
            revision = json.loads(row["payload"])["revision"]
        else:
            topic = self.row("SELECT * FROM topics WHERE id = ?", resource)
            if topic is None:
                raise missing()
            self.access(principal, topic["conversation"])
            revision = topic["revision"]
        return dict(kind=kind, resourceId=resource, revision=revision)

    def record_seen(self, principal: Principal, payload: Object) -> Object:
        row = self.message_row(principal, payload["messageId"])
        member = self.access(principal, row["conversation"])
        revision = json.loads(row["payload"])["revision"]
        if revision != payload["revision"]:
            raise stale(revision)
        if not payload["evidence"].startswith(principal.role + "-"):
            raise forbidden()
        seen = self.row(
            "SELECT * FROM seen WHERE message = ? AND revision = ? AND viewer = ?",
            row["id"],
            revision,
            principal.endpoint_id,
        )
        if seen is not None:
            return _seen_fact(seen)
        now = utc_now()
        with self.write():
            self.run(
                """INSERT INTO seen VALUES (?, ?, ?, ?, ?, ?)""",
                row["id"],
                revision,
                principal.endpoint_id,
                member["epoch"],
                payload["evidence"],
                now,
            )
            for peer in self.rooms.members(row["conversation"]):
                self.emit(
                    peer["endpoint"],
                    "seen-receipts",
                    row["conversation"],
                    row["id"],
                    peer["epoch"],
                    subject=principal.endpoint_id,
                    subject_epoch=member["epoch"],
                )
        return dict(
            messageId=row["id"],
            revision=revision,
            viewerEndpointId=principal.endpoint_id,
            evidence=payload["evidence"],
            recordedAt=now,
        )

    def seen_page(
        self, principal: Principal, message: str, revision: int, after: str | None, limit: int
    ) -> Object:
        current = self.message_row(principal, message)
        if revision != json.loads(current["payload"])["revision"]:
            raise missing()
        key = 0
        if after is not None:
            digits, separator, _ = after.partition(".")
            if not (separator and digits.isdecimal() and digits.isascii() and len(digits) < 19):
                raise cursor_error()
            key = int(digits)
            if not hmac.compare_digest(after, self.seen_cursor(principal, message, revision, key)):
                raise cursor_error()
        rows = self.rows(
            """SELECT s.*, s.rowid AS position FROM seen AS s JOIN membership AS m ON m.endpoint = s.viewer
               WHERE s.message = ? AND s.revision = ? AND s.rowid > ? AND m.conversation = ?
                 AND m.active = 1 AND m.epoch = s.epoch ORDER BY s.rowid LIMIT ?""",
            message,
            revision,
            key,
            current["conversation"],
            limit + 1,
        )
        return dict(
            receipts=[_seen_fact(row) for row in rows[:limit]],
            nextAfter=self.seen_cursor(principal, message, revision, rows[limit - 1]["position"])
            if len(rows) > limit
            else None,
        )

    def seen_cursor(self, principal: Principal, message: str, revision: int, position: int) -> str:
        value = encode([principal.endpoint_id, message, revision, position])
        digest = hmac.digest(self.cursor_key, value, "sha256").hex()
        return f"{position}.{digest}"

    def audit(self, actor: str | None, operation: str, resource: str) -> None:
        self.run(
            "INSERT INTO audit(actor, operation, resource, occurred) VALUES (?, ?, ?, ?)",
            actor,
            operation,
            resource,
            utc_now(),
        )

    def set_membership(self, endpoint: str, conversation: str, active: bool) -> None:
        self.rooms.set_membership(endpoint, conversation, active)

    def rotate(self, endpoint: str, *, revoke: bool) -> str | None:
        if self.row("SELECT 1 FROM endpoints WHERE id = ?", endpoint) is None:
            raise missing()
        token = None if revoke else secrets.token_urlsafe(32)
        # Authority ends at the database commit. If the recoverable secret
        # update fails, the former secret is already invalid and bootstrap
        # will never reissue it. An operator can retry rotation.
        with self.write():
            self.fence_credential(endpoint, token)
        self.sync_credential(endpoint, token)
        return token

    def fence_credential(self, endpoint: str, token: str | None) -> None:
        """Replace, or revoke when the token is None, inside the caller's write transaction."""
        self.run(
            "UPDATE credential_grants SET verifier = ?, generation = generation + 1 WHERE endpoint = ?",
            verifier(token) if token is not None else None,
            endpoint,
        )
        self.run("UPDATE consumers SET lease = ? WHERE endpoint = ?", uuid4().hex, endpoint)
        self.run(
            "DELETE FROM collected WHERE consumer IN (SELECT id FROM consumers WHERE endpoint = ?)",
            endpoint,
        )
        if token is None:
            self.run(
                "UPDATE room_wakes SET state = 'suppressed' WHERE endpoint = ? AND state = 'queued'",
                endpoint,
            )
        self.audit(None, "credential-revoked" if token is None else "credential-rotated", endpoint)

    def sync_credential(self, endpoint: str, token: str | None) -> None:
        """Bring the private bootstrap credentials in line after a committed fence."""
        credentials = load_credentials(self.workspace.path)
        if token is None and endpoint not in credentials:
            return
        if token is None:
            credentials.pop(endpoint, None)
        else:
            credentials[endpoint] = token
        save_credentials(self.workspace.path, credentials)

    def add_consumer(self, endpoint: str, consumer_id: str, scope: str | None) -> None:
        """Provision another durable consumer for an existing endpoint credential."""
        owner = self.row("SELECT scope FROM endpoints WHERE id = ?", endpoint)
        if owner is None or (owner["scope"] is not None and scope != owner["scope"]):
            raise missing()
        count = self.row("SELECT COUNT(*) AS count FROM consumers WHERE endpoint = ?", endpoint)
        assert count is not None
        if count["count"] >= 32:
            raise invalid()
        with self.write():
            self.run(
                "INSERT INTO consumers(id, endpoint, scope, lease) VALUES (?, ?, ?, ?)",
                identifier(consumer_id),
                identifier(endpoint),
                scope,
                uuid4().hex,
            )

    def fence_consumer(self, consumer_id: str) -> None:
        if self.row("SELECT 1 FROM consumers WHERE id = ?", consumer_id) is None:
            raise missing()
        with self.write():
            self.run("UPDATE consumers SET lease = ? WHERE id = ?", uuid4().hex, consumer_id)
            self.run("DELETE FROM collected WHERE consumer = ?", consumer_id)

    def bind_source(self, topic: str, source: str, revision: str, text: str) -> None:
        if len(text.encode("utf-8")) > MAX_PAGE:
            raise invalid()
        with self.write():
            self.run(
                "INSERT INTO external_sources(topic, id, revision, text) VALUES (?, ?, ?, ?)",
                identifier(topic),
                identifier(source),
                identifier(revision),
                text,
            )

    def revoke_source(self, topic: str, source: str, revision: str) -> None:
        with self.write():
            self.run(
                "UPDATE external_sources SET active = 0 WHERE topic = ? AND id = ? AND revision = ?",
                topic,
                source,
                revision,
            )

    def add_direct(
        self, conversation_id: str, topic_id: str, participants: tuple[str, str]
    ) -> None:
        """Provision a direct topic with two fixed participants."""
        with self.write():
            self.run(
                "INSERT INTO conversations(id, kind, name) VALUES (?, 'direct', ?)",
                identifier(conversation_id),
                conversation_id,
            )
            self.run(
                "INSERT INTO topics(id, conversation) VALUES (?, ?)",
                identifier(topic_id),
                conversation_id,
            )
            for endpoint in participants:
                self.run(
                    "INSERT INTO membership VALUES (?, ?, 1, 1, 1, 0)",
                    conversation_id,
                    identifier(endpoint),
                )

    def ensure_direct_endpoint(
        self, endpoint: str, conversation: str, topic: str, *, guided: bool | None = None
    ) -> str:
        """Provision a credential that can only participate in this private direct."""
        endpoint, conversation, topic = map(identifier, (endpoint, conversation, topic))
        human = self.workspace.human.endpoint_id
        existing = self.row(
            """SELECT e.trust, e.scope, e.guided, c.kind AS conversation_kind, c.state, t.id AS topic
               FROM endpoints AS e
               LEFT JOIN conversations AS c ON c.id = e.scope
               LEFT JOIN topics AS t ON t.conversation = c.id AND t.id = ?
               WHERE e.id = ?""",
            topic,
            endpoint,
        )
        if existing is None:
            with self.write():
                # The owner's trusted control plane provisions it, so the owner accepts it.
                self.run(
                    """INSERT INTO endpoints(id, label, trust, attested_by, guided, scope)
                       VALUES (?, ?, 'member', 'owner', ?, ?)""",
                    endpoint,
                    endpoint,
                    bool(guided),
                    conversation,
                )
                self.run("INSERT INTO credential_grants VALUES (?, 0, NULL)", endpoint)
                self.run(
                    "INSERT INTO conversations(id, kind, name) VALUES (?, 'direct', ?)",
                    conversation,
                    conversation,
                )
                self.run("INSERT INTO topics(id, conversation) VALUES (?, ?)", topic, conversation)
                for participant in (human, endpoint):
                    self.run(
                        "INSERT INTO membership VALUES (?, ?, 1, 1, 1, 0)",
                        conversation,
                        participant,
                    )
        elif (
            existing["trust"] == OWNER
            or existing["scope"] != conversation
            or existing["conversation_kind"] != "direct"
            or existing["topic"] != topic
            or existing["state"] != "open"
            or any(
                self.member(participant, conversation) is None for participant in (human, endpoint)
            )
        ):
            raise missing()
        elif guided is not None and existing["guided"] != guided:
            with self.write():
                self.run("UPDATE endpoints SET guided = ? WHERE id = ?", guided, endpoint)
        token = load_credentials(self.workspace.path).get(endpoint)
        grant = self.row("SELECT verifier FROM credential_grants WHERE endpoint = ?", endpoint)
        assert grant is not None
        if token is not None and hmac.compare_digest(verifier(token), grant["verifier"] or ""):
            return token
        replacement = self.rotate(endpoint, revoke=False)
        assert replacement is not None
        return replacement

    def disconnect_direct_endpoint(self, endpoint: str, conversation: str) -> None:
        """Fence the scoped endpoint and both members' access to this direct."""
        owner = self.row("SELECT trust, scope FROM endpoints WHERE id = ?", endpoint)
        if owner is None or owner["trust"] == OWNER or owner["scope"] != conversation:
            raise missing()
        with self.write():
            self.run("UPDATE membership SET active = 0 WHERE conversation = ?", conversation)
        self.rotate(endpoint, revoke=True)


def _gap() -> WireError:
    return WireError(409, "receipt_gap", "An outstanding delivery has not been collected.")


def _anchor_identity(anchor: Object) -> tuple[Any, ...]:
    source = anchor["source"]
    return (
        source["kind"],
        source.get("messageId") or source.get("sourceId"),
        source["revision"],
        anchor["start"],
        anchor["end"],
    )


def _seen_fact(row: sqlite3.Row) -> Object:
    return dict(
        messageId=row["message"],
        revision=row["revision"],
        viewerEndpointId=row["viewer"],
        evidence=row["evidence"],
        recordedAt=row["recorded"],
    )
