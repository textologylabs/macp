"""Capability evidence scoped to an exact tool and driver version."""

from __future__ import annotations

import json
from contextlib import nullcontext

from macpd.ledger import Ledger, Object, _known_reason
from macpd.ledger.views import _capabilities
from macpd.store.wire import invalid


class Proofs:
    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.store = ledger.store

    def record(
        self,
        session_id: str,
        capability: str,
        *,
        result: str,
        source: str,
        reason: str | None = None,
        detail: str | None = None,
        tool_version: str | None = None,
        driver_version: str | None = None,
        in_transaction: bool = False,
    ) -> bool:
        """Record a free check or the first observation of behavior in real use."""
        if source not in {"free-check", "first-use"} or result not in {"proven", "failed"}:
            raise invalid()
        if reason is not None and (result != "failed" or not _known_reason(reason)):
            raise invalid()
        with self.store.condition, nullcontext() if in_transaction else self.store.write():
            session = self.ledger._session(session_id)
            tool, driver = session["tool_version"], session["driver_version"]
            if (
                not tool
                or not driver
                or tool_version not in (None, tool)
                or driver_version not in (None, driver)
                or not json.loads(session["declared_capabilities"]).get(capability)
            ):
                return False
            key = (session["connector"], session["adapter"], tool, driver, capability)
            previous = self.store.row(
                """SELECT result, source, detail FROM capability_proofs WHERE connector = ? AND adapter = ?
                   AND tool_version = ? AND driver_version = ? AND capability = ?""",
                *key,
            )
            if previous is not None and (
                previous["source"] == "first-use"
                and (source == "free-check" and result == "proven")
                or previous["result"] == "failed"
                and source == "first-use"
                or previous["source"] == source
                and previous["result"] == result
            ):
                return False
            self.store.run(
                """INSERT INTO capability_proofs(connector, adapter, tool_version, driver_version,
                                                capability, result, source, at, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(connector, adapter, tool_version, driver_version, capability)
                   DO UPDATE SET result = excluded.result, source = excluded.source,
                                 at = excluded.at, detail = excluded.detail""",
                *key,
                result,
                source,
                self.ledger._now(),
                reason or detail,
            )
            return True

    def resolve(self, session_id: str) -> Object:
        with self.store.condition:
            return _capabilities(self.store, self.ledger._session(session_id))
