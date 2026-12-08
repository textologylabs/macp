"""Wake on demand: one ``capability/wake/deliver`` per new message, with no resident waiter.

When mail reaches the inbox of an endpoint whose provider has Wake, the waker records one wake
for that message and sends it through the capability router, which starts the provider program
if it is not running. The program's process host stops it again when it is idle, so nothing
keeps running only to wait for mail.

Each wake is recorded before it is sent and never sent twice. A wake that may have reached the
provider when the service stopped is settled as ``unknown`` on the next start, not resent. An
endpoint has at most one wake in flight; the next waits for the provider's answer.

Only mail that arrives once an endpoint is eligible is woken. Each endpoint's wake mark starts
at its inbox high-water mark when it is verified, and again when the waker starts, so mail it
received before then (often already read) never wakes it.

Endpoints whose sessions the core manages are left out: their mail reaches them through
``session/deliver``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from sqlite3 import Row

from macpd.store.connector_schema import WAKE_MARK_RAISE
from macpd.store.kernel import Object, Store
from macpd.store.wire import utc_now

from .capabilities import CapabilityAbsent, CapabilityRouter

CAPABILITY = "wake"
OUTCOMES = frozenset({"woken", "awake", "unreachable"})
_LOG = logging.getLogger(__name__)

_NEW_MAIL = """
SELECT i.endpoint, i.position, i.message, t.conversation
FROM endpoints AS e JOIN inbox AS i ON i.endpoint = e.id
JOIN messages AS m ON m.id = i.message JOIN topics AS t ON t.id = m.topic
LEFT JOIN wake_marks AS w ON w.endpoint = e.id
WHERE e.trust = 'verified' AND e.attested_by = ? AND i.position > COALESCE(w.position, 0)
  AND NOT EXISTS (SELECT 1 FROM managed_session_starts AS s WHERE s.endpoint = e.id)
  AND NOT EXISTS (SELECT 1 FROM sessions AS s WHERE s.endpoint = e.id AND s.kind = 'managed')
ORDER BY i.endpoint, i.position
"""
_DUE = """
SELECT w.endpoint, w.message, w.conversation, e.host_ref
FROM wakes AS w JOIN endpoints AS e ON e.id = w.endpoint
WHERE w.state = 'pending'
  AND NOT EXISTS (
      SELECT 1 FROM wakes AS f WHERE f.endpoint = w.endpoint AND f.state = 'sending'
  )
  AND w.position = (
      SELECT MIN(p.position) FROM wakes AS p WHERE p.endpoint = w.endpoint AND p.state = 'pending'
  )
ORDER BY w.recorded, w.endpoint
"""
_ELIGIBLE = """
SELECT e.id FROM endpoints AS e WHERE e.trust = 'verified' AND e.attested_by = ?
"""


class Waker:
    """Record and send wakes for endpoints attested by the given providers."""

    def __init__(self, store: Store, router: CapabilityRouter, providers: Iterable[str]) -> None:
        self.store = store
        self.router = router
        self.providers = tuple(sorted(set(providers)))
        self._tasks: set[asyncio.Task[None]] = set()

    def recover(self) -> None:
        """Settle wakes that were in flight when the service stopped. They are not resent.

        Mail already in an eligible endpoint's inbox is not new: it arrived while no waker ran
        for its provider, for example before the provider's manifest declared Wake.
        """
        with self.store.condition, self.store.write():
            self.store.run(
                "UPDATE wakes SET state = 'unknown', settled = ? WHERE state = 'sending'",
                utc_now(),
            )
            for provider in self.providers:
                for row in self.store.rows(_ELIGIBLE, provider):
                    self.store.run(WAKE_MARK_RAISE, row["id"], row["id"])

    def pulse(self) -> None:
        """Record wakes for new mail and start sending the ones that are due."""
        self.collect()
        for row in self._claim():
            task = asyncio.create_task(self._send(row))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def collect(self) -> None:
        """Record one pending wake per new inbox message of each eligible endpoint."""
        with self.store.condition:
            found = [
                row for provider in self.providers for row in self.store.rows(_NEW_MAIL, provider)
            ]
            if not found:
                return
            now = utc_now()
            with self.store.write():
                for row in found:
                    self.store.run(
                        """INSERT INTO wakes(endpoint, message, position, conversation, state,
                                             recorded)
                           VALUES (?, ?, ?, ?, 'pending', ?) ON CONFLICT DO NOTHING""",
                        row["endpoint"],
                        row["message"],
                        row["position"],
                        row["conversation"],
                        now,
                    )
                    self.store.run(
                        """INSERT INTO wake_marks(endpoint, position) VALUES (?, ?)
                           ON CONFLICT(endpoint)
                           DO UPDATE SET position = MAX(position, excluded.position)""",
                        row["endpoint"],
                        row["position"],
                    )

    def _claim(self) -> list[Row]:
        """Mark each endpoint's oldest due wake as sending, before anything is sent."""
        with self.store.condition:
            due = self.store.rows(_DUE)
            if due:
                with self.store.write():
                    for row in due:
                        self.store.run(
                            """UPDATE wakes SET state = 'sending'
                               WHERE endpoint = ? AND message = ? AND state = 'pending'""",
                            row["endpoint"],
                            row["message"],
                        )
        return due

    async def _send(self, row: Row) -> None:
        endpoint: Object = {"address": row["endpoint"]}
        if row["host_ref"] is not None:
            endpoint["hostRef"] = row["host_ref"]
        params: Object = {
            "endpoint": endpoint,
            "messageId": row["message"],
            "conversationId": row["conversation"],
        }
        try:
            result = await self.router.call(row["endpoint"], CAPABILITY, "deliver", params)
        except CapabilityAbsent:
            state = "absent"
        except Exception:
            _LOG.warning("A wake could not be delivered.")
            state = "failed"
        else:
            outcome = result.get("outcome")
            state = outcome if isinstance(outcome, str) and outcome in OUTCOMES else "failed"
        self._settle(row, state)

    def _settle(self, row: Row, state: str) -> None:
        with self.store.condition, self.store.write():
            self.store.run(
                """UPDATE wakes SET state = ?, settled = ?
                   WHERE endpoint = ? AND message = ? AND state = 'sending'""",
                state,
                utc_now(),
                row["endpoint"],
                row["message"],
            )

    async def close(self) -> None:
        """Stop sending. A wake cut off here stays in flight and is settled on recovery.

        Mail that arrived since the last pulse is recorded first, so the next start does not
        take it for old mail.
        """
        try:
            self.collect()
        except Exception:
            _LOG.warning("New mail could not be recorded for wakes at the stop.")
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
