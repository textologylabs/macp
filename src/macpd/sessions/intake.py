"""Admit and schedule directed requests from managed session inbox obligations."""

from __future__ import annotations

from sqlite3 import Row

from macpd.ledger import DeliveryItem, Ledger, conflict, timestamp, transitions

from .frames import allowed_operations, recipient
from .limits import QUEUE_TTL

_INBOX_REQUESTS = """
SELECT s.id AS session, r.id AS request, r.message, o.epoch AS recipient_epoch,
       json_extract(m.payload, '$.revision') AS message_revision,
       json_extract(m.payload, '$.committedAt') AS committed
FROM sessions AS s JOIN conversations AS c ON c.id = s.conversation
JOIN obligations AS o ON o.recipient = s.endpoint
JOIN request_details AS r USING(message, recipient)
JOIN messages AS m ON m.id = o.message
JOIN topics AS t ON t.id = m.topic AND t.conversation = s.conversation
WHERE s.kind = 'managed' AND c.kind = 'direct' AND o.state = 'pending'
  AND s.state NOT IN ('lost', 'stopped') AND m.sender != s.endpoint
  AND (? IS NULL OR s.id = ?)
  AND NOT EXISTS (
      SELECT 1 FROM delivery_items AS i JOIN deliveries AS d ON d.id = i.delivery
      WHERE d.session = s.id AND i.request = r.id
  )
ORDER BY m.serial
"""

_WAITING = """
SELECT d.* FROM deliveries AS d JOIN sessions AS s ON s.id = d.session
JOIN conversations AS c ON c.id = s.conversation
JOIN delivery_items AS i ON i.delivery = d.id AND i.ordinal = 1
JOIN messages AS m ON m.id = i.message
JOIN topics AS t ON t.id = m.topic AND t.conversation = c.id
LEFT JOIN managed_handoffs AS h ON h.delivery = d.id
WHERE s.kind = 'managed' AND d.kind = 'request' AND c.kind = 'direct'
  AND d.state IN ('pending', 'held', 'queued') AND h.delivery IS NULL
ORDER BY d.rowid
"""


class Intake:
    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.store = ledger.store

    def ingest(self, session_id: str | None = None) -> list[Row]:
        """Consume each eligible request once, including held and expired attempts."""
        with self.store.condition, self.store.write():
            now = self.ledger._now()
            created = []
            for candidate in self.store.rows(_INBOX_REQUESTS, session_id, session_id):
                session = self.ledger._session(candidate["session"])
                if not self.ledger.managed_request_current(session, candidate):
                    continue
                principal = recipient(self.store, session["endpoint"])
                message = self.store.message_row(principal, candidate["message"])
                allowed = allowed_operations(
                    self.store, session, self.store.present(principal, message)
                )
                accepted_at = min(timestamp(now), timestamp(candidate["committed"]))
                ttl = (accepted_at + QUEUE_TTL).isoformat()
                delivery = self.ledger.create_delivery(
                    session["id"],
                    "request",
                    [DeliveryItem(candidate["message"], candidate["request"])],
                    ttl,
                    allowed_ops=allowed,
                    in_transaction=True,
                    allow_expired=True,
                )
                if delivery["expires"] <= now:
                    delivery = self.ledger._advance_delivery(
                        delivery["id"], "expired", attester="manager"
                    )
                elif self.ledger._agent_originated(delivery):
                    delivery = self.ledger._advance_delivery(
                        delivery["id"], "held", attester="manager", held_reason="agent-budget"
                    )
                created.append(delivery)
            return created

    def schedule(self) -> list[Row]:
        """Expire unhanded work and reserve the available slots in request order."""
        with self.store.condition, self.store.write():
            queued = []
            now = self.ledger._now()
            for delivery in self.store.rows(_WAITING):
                session = self.ledger._session(delivery["session"])
                delivery_id = delivery["id"]
                if delivery["expires"] <= now:
                    self.ledger._advance_delivery(delivery_id, "expired", attester="manager")
                    continue
                item = self.store.row(
                    "SELECT * FROM delivery_items WHERE delivery = ? AND ordinal = 1", delivery_id
                )
                if (
                    item is None
                    or not self.ledger.managed_request_current(session, item)
                    or session["state"] in transitions("session")["terminal"]
                ):
                    self.ledger._advance_delivery(delivery_id, "cancelled", attester="manager")
                    continue
                if delivery["state"] == "queued":
                    queued.append(delivery)
                    continue
                reason = self.ledger._hold_reason(session, delivery)
                if delivery["state"] == "held":
                    if reason == delivery["held_reason"]:
                        continue
                    self.ledger._advance_delivery(delivery_id, "pending", attester="manager")
                if reason is not None:
                    self.ledger._advance_delivery(
                        delivery_id, "held", attester="manager", held_reason=reason
                    )
                elif session["state"] == "ready" and session["native_id"] is not None:
                    queued.append(
                        self.ledger._advance_delivery(delivery_id, "queued", attester="manager")
                    )
            return queued

    def retry(self, delivery_id: str) -> Row:
        with self.store.condition, self.store.write():
            old = self.ledger._delivery(delivery_id)
            session = self.ledger._session(old["session"])
            item = self.store.row(
                "SELECT * FROM delivery_items WHERE delivery = ? AND ordinal = 1", delivery_id
            )
            if (
                item is None
                or session["kind"] != "managed"
                or old["kind"] != "request"
                or not self.ledger.managed_request_current(session, item)
            ):
                raise conflict()
            retry = self.ledger.create_delivery(
                session["id"],
                "request",
                [DeliveryItem(item["message"], item["request"])],
                (timestamp(self.ledger._now()) + QUEUE_TTL).isoformat(),
                retry_of=delivery_id,
                in_transaction=True,
            )
            if self.ledger._agent_originated(retry):
                return self.ledger._advance_delivery(
                    retry["id"], "held", attester="manager", held_reason="agent-budget"
                )
            return retry
