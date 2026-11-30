"""Persist a requested action's condition independently of delivery and read cursors."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any

from macpd.store.wire import WireError, forbidden, missing, stale

if TYPE_CHECKING:
    from macpd.store.kernel import Principal, Store

HOLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS action_holds (
  owner TEXT NOT NULL, action TEXT NOT NULL, message TEXT NOT NULL REFERENCES messages(id),
  revision INTEGER NOT NULL, viewer TEXT NOT NULL REFERENCES endpoints(id),
  owner_epoch INTEGER NOT NULL, viewer_epoch INTEGER NOT NULL,
  condition TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(owner, action)
);
CREATE INDEX IF NOT EXISTS action_holds_by_message ON action_holds(message);
"""


def hold(
    store: Store, actor: Principal, owner: str, action: str, operation: str, value: dict[str, Any]
) -> dict[str, Any]:
    if operation not in ("approve", "read") and owner != actor.endpoint_id:
        raise forbidden()
    with store.write():
        row: sqlite3.Row | None = store.row(
            "SELECT * FROM action_holds WHERE owner=? AND action=?", owner, action
        )
        if operation == "create":
            message = store.message_row(actor, value["messageId"])
            reader = next(
                (
                    p
                    for p in store.rooms.members(message["conversation"])
                    if p["endpoint"] == value["viewerEndpointId"]
                ),
                None,
            )
            member = store.access(actor, message["conversation"])
            revision = json.loads(message["payload"])["revision"]
            if revision != value["revision"]:
                raise stale(revision)
            if (
                reader is None
                or reader["since"] > message["serial"]
                or not store.rooms.fork_visible(message["id"], reader["since"])
            ):
                raise missing()
            key = (
                message["id"],
                revision,
                value["viewerEndpointId"],
                member["epoch"],
                reader["epoch"],
                value["condition"],
            )
            if (
                row is not None
                and tuple(
                    row[k]
                    for k in (
                        "message",
                        "revision",
                        "viewer",
                        "owner_epoch",
                        "viewer_epoch",
                        "condition",
                    )
                )
                != key
            ):
                raise WireError(409, "idempotency_conflict", "This action already exists.")
            store.run(
                "INSERT OR IGNORE INTO action_holds VALUES (?,?,?,?,?,?,?,?,'pending')",
                owner,
                action,
                *key,
            )
            row = store.row("SELECT * FROM action_holds WHERE owner=? AND action=?", owner, action)
        if row is None or actor.endpoint_id not in (owner, row["viewer"]):
            raise missing()
        message = store.message_row(actor, row["message"])
        for endpoint, epoch in ((owner, row["owner_epoch"]), (row["viewer"], row["viewer_epoch"])):
            current = store.member(endpoint, message["conversation"])
            if current is None or current["epoch"] != epoch:
                raise missing()
        current_revision = json.loads(message["payload"])["revision"]
        if current_revision != row["revision"]:
            raise stale(current_revision)
        state = row["state"]
        if operation == "approve" and (
            actor.endpoint_id != row["viewer"] or row["condition"] != "approval"
        ):
            raise forbidden()
        if state == "pending":
            if row["condition"] == "seen":
                evidence = store.row(
                    "SELECT 1 FROM seen WHERE message=? AND revision=? AND viewer=? AND epoch=?",
                    row["message"],
                    row["revision"],
                    row["viewer"],
                    row["viewer_epoch"],
                )
                if evidence:
                    state = "eligible"
            elif operation == "approve":
                state = "eligible"
        if operation == "cancel" and state != "claimed":
            state = "cancelled"
        if operation == "claim":
            if state != "eligible":
                raise WireError(409, "action_unavailable", "This action cannot be claimed.")
            state = "claimed"
        if state != row["state"]:
            store.run(
                "UPDATE action_holds SET state=? WHERE owner=? AND action=?", state, owner, action
            )
            store.audit(actor.endpoint_id, "hold-" + state, action)
        return dict(
            actionId=action,
            ownerEndpointId=owner,
            condition=row["condition"],
            state=state,
            messageId=row["message"],
            revision=row["revision"],
            viewerEndpointId=row["viewer"],
        )


def find_holds(store: Store, actor: Principal, message_id: str) -> dict[str, Any]:
    message = store.message_row(actor, message_id)
    revision = json.loads(message["payload"])["revision"]
    rows = store.rows(
        """SELECT h.owner, h.action FROM action_holds AS h
           JOIN membership AS owner ON owner.endpoint = h.owner AND owner.conversation = ?
              AND owner.active = 1 AND owner.epoch = h.owner_epoch
           JOIN membership AS viewer ON viewer.endpoint = h.viewer AND viewer.conversation = owner.conversation
              AND viewer.active = 1 AND viewer.epoch = h.viewer_epoch
           WHERE h.message = ? AND h.revision = ? AND (h.owner = ? OR h.viewer = ?)
           ORDER BY h.rowid LIMIT 100""",
        message["conversation"],
        message_id,
        revision,
        actor.endpoint_id,
        actor.endpoint_id,
    )
    return dict(holds=[hold(store, actor, row["owner"], row["action"], "read", {}) for row in rows])
