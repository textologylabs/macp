"""Open registration, trust levels, join codes and attestations.

Any client that speaks MACP may register with a free-text label, a title and an optional
opaque host reference. The core never checks the label or the host reference against a list.

Trust levels:

- ``owner``: the workspace's person. Only bootstrap creates it.
- ``verified``: the core started the session through a connector, or a provider attested
  it. ``attested_by`` names the provider.
- ``member``: the owner accepted it, by matching join codes or by standing trust for its
  label. ``attested_by`` is ``owner``.
- ``guest``: registered on its own and not yet accepted. It may talk to the owner and in
  rooms it was added to. It may not read the directory or message other endpoints unprompted.

Sessions the core starts are verified but scoped to their own direct, and scoped endpoints may
not read the directory either: a started session sees what its conversation needs, as before.

Presence comes from the endpoint's latest session where there is one. A self-registered client
has no session, so it shows as Away only when something calls ``set_presence``. The process
host and the wire routes are meant to do that; nothing in the core does yet.

On one computer every agent runs as the same user as the store, so trust cannot stop a
hostile process of that user. It prevents mistakes, such as a wrong session or a fork acting
as its parent, and shows what is proven.

Methods expect the caller to hold the store's condition, as the store's own methods do,
except ``attest``, which calls a provider and takes the lock itself.
"""

from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from macpd.store.connector_schema import WAKE_MARK_RAISE
from macpd.store.wire import encode, forbidden, identifier, invalid, missing
from macpd.store.workspace import verifier

if TYPE_CHECKING:
    from macpd.store.kernel import Object, Principal, Store

OWNER, VERIFIED, MEMBER, GUEST = "owner", "verified", "member", "guest"
OWNER_ATTESTER = "owner"
JOIN_TTL = timedelta(minutes=15)
LABEL_LIMIT = 128
TITLE_LIMIT = 256
# The identity/attest contract allows 512 characters. Registration allows 512 UTF-8 bytes,
# which is never more characters, so any registered host reference can be attested.
HOST_REF_LIMIT = 512
EVIDENCE_LIMIT = 16 * 1024
_SETTABLE_PRESENCE = frozenset({"ready", "working", "away"})
# A session that cannot take a turn shows its endpoint as Away.
_SESSION_PRESENCE = {
    "working": "working",
    "waiting-permission": "working",
    "away": "away",
    "blocked": "away",
    "stopped": "away",
    "lost": "away",
    "closed": "closed",
}


@dataclass(frozen=True)
class JoinCode:
    request_id: str
    code: str
    expires_at: str


@dataclass(frozen=True)
class Registration:
    endpoint_id: str
    consumer_id: str
    conversation_id: str
    topic_id: str
    token: str = field(repr=False)
    trust: str
    # No fork_of: the registrant may be a guest, and guests do not learn other addresses.
    join: JoinCode | None = None


class Attester(Protocol):
    """A provider with Identity. ``attest`` carries one ``identity/attest`` call."""

    @property
    def provider_id(self) -> str: ...

    @property
    def label(self) -> str: ...

    def attest(self, request: Object, /) -> Object: ...


def _text(value: object, limit: int) -> str:
    """Opaque display text: nonempty, bounded and free of control characters."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode("utf-8", "surrogatepass")) > limit
        or any(ord(character) < 32 or 127 <= ord(character) < 160 for character in value)
    ):
        raise invalid()
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise invalid() from error
    return value


def _provider(value: str) -> str:
    if value == OWNER_ATTESTER:
        raise invalid()
    return identifier(value)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _moment(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _names(endpoint: str) -> tuple[str, str, str]:
    """The consumer, owner direct and topic of a registered endpoint."""
    return f"{endpoint}.inbox", f"{endpoint}.owner", f"{endpoint}.general"


class Identity:
    def __init__(self, store: Store):
        self.store = store
        self.clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    # Registration

    def register(
        self, label: str, title: str, host_ref: str | None = None, token: str | None = None
    ) -> Registration:
        """Register a client. The same address comes back only with the old token."""
        label, title = _text(label, LABEL_LIMIT), _text(title, TITLE_LIMIT)
        if host_ref is not None:
            host_ref = _text(host_ref, HOST_REF_LIMIT)
        proof = (
            verifier(token)
            if isinstance(token, str) and token and token.isascii() and len(token) <= 128
            else None
        )
        now = self.clock()
        with self.store.write():
            if host_ref is None:
                # Without a host reference the token alone finds the address, so a guest
                # without one can still come back for a fresh join code.
                same = (
                    None
                    if proof is None
                    else self.store.row(
                        """SELECT e.* FROM endpoints AS e
                           JOIN credential_grants AS g ON g.endpoint = e.id
                           JOIN consumers AS c ON c.endpoint = e.id AND c.id = e.id || '.inbox'
                           WHERE g.verifier = ? AND e.host_ref IS NULL AND e.scope IS NULL
                             AND e.trust <> 'owner' AND e.presence <> 'closed'""",
                        proof,
                    )
                )
                if same is not None:
                    assert token is not None
                    return self._renew(same, token, now)
                return self._create(label, title, None, None, now)
            live = self.store.rows(
                """SELECT e.*, g.verifier FROM endpoints AS e
                   JOIN credential_grants AS g ON g.endpoint = e.id
                   WHERE e.host_ref = ? AND e.presence <> 'closed' AND g.verifier IS NOT NULL
                   ORDER BY e.fork_of IS NOT NULL, e.rowid""",
                host_ref,
            )
            same = next(
                (
                    row
                    for row in live
                    if proof is not None and hmac.compare_digest(row["verifier"], proof)
                ),
                None,
            )
            if same is not None:
                assert token is not None
                return self._renew(same, token, now)
            return self._create(label, title, host_ref, live[0]["id"] if live else None, now)

    def _create(
        self, label: str, title: str, host_ref: str | None, fork_of: str | None, now: datetime
    ) -> Registration:
        endpoint = f"ep-{uuid4().hex}"
        consumer, direct, topic = _names(endpoint)
        # Standing trust is for new endpoints. A possible fork always asks the owner.
        standing = fork_of is None and (
            self.store.row("SELECT 1 FROM standing_trust WHERE label = ?", label) is not None
        )
        trust = MEMBER if standing else GUEST
        token = secrets.token_urlsafe(32)
        self.store.run(
            """INSERT INTO endpoints(id, label, title, host_ref, trust, attested_by, fork_of, guided)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0)""",
            endpoint,
            label,
            title,
            host_ref,
            trust,
            OWNER_ATTESTER if standing else "",
            fork_of,
        )
        self.store.run("INSERT INTO credential_grants VALUES (?, 1, ?)", endpoint, verifier(token))
        self.store.run(
            "INSERT INTO consumers(id, endpoint, lease) VALUES (?, ?, ?)",
            consumer,
            endpoint,
            uuid4().hex,
        )
        self.store.run(
            "INSERT INTO conversations(id, kind, name) VALUES (?, 'direct', ?)", direct, direct
        )
        self.store.run("INSERT INTO topics(id, conversation) VALUES (?, ?)", topic, direct)
        for participant in (self.store.workspace.human.endpoint_id, endpoint):
            self.store.run("INSERT INTO membership VALUES (?, ?, 1, 1, 1, 0)", direct, participant)
        self.store.audit(None, "endpoint-registered", endpoint)
        return Registration(
            endpoint,
            consumer,
            direct,
            topic,
            token,
            trust,
            self._issue(endpoint, now) if trust == GUEST else None,
        )

    def _renew(self, row: sqlite3.Row, token: str, now: datetime) -> Registration:
        endpoint = row["id"]
        if row["presence"] == "away":
            self.store.run("UPDATE endpoints SET presence = 'ready' WHERE id = ?", endpoint)
        join = None
        if row["trust"] == GUEST:
            pending = self.store.row(
                "SELECT * FROM join_requests WHERE endpoint = ? AND state = 'pending'", endpoint
            )
            if pending is not None and _moment(pending["expires"]) > now:
                join = JoinCode(pending["id"], pending["code"], pending["expires"])
            else:
                if pending is not None:
                    self._settle(pending["id"], "expired", now)
                join = self._issue(endpoint, now)
        consumer, direct, topic = _names(endpoint)
        return Registration(endpoint, consumer, direct, topic, token, row["trust"], join)

    # Join requests

    def _issue(self, endpoint: str, now: datetime) -> JoinCode:
        join = JoinCode(
            f"join-{uuid4().hex}", f"{secrets.randbelow(10**6):06d}", _stamp(now + JOIN_TTL)
        )
        self.store.run(
            "INSERT INTO join_requests(id, endpoint, code, created, expires) VALUES (?, ?, ?, ?, ?)",
            join.request_id,
            endpoint,
            join.code,
            _stamp(now),
            join.expires_at,
        )
        return join

    def _settle(self, request: str, state: str, now: datetime) -> None:
        # The code is only kept while the owner can still be shown it.
        self.store.run(
            "UPDATE join_requests SET state = ?, code = NULL, settled = ? WHERE id = ?",
            state,
            _stamp(now),
            request,
        )

    def _owner(self, principal: Principal) -> None:
        if not principal.owner or principal.scope is not None:
            raise forbidden()

    def join_requests(self, principal: Principal) -> Object:
        """The pending join requests the owner can accept, with their codes."""
        self._owner(principal)
        now = self.clock()
        rows = self.store.rows(
            """SELECT j.*, e.label, e.title, e.fork_of FROM join_requests AS j
               JOIN endpoints AS e ON e.id = j.endpoint
               WHERE j.state = 'pending' AND e.trust = 'guest' AND e.presence <> 'closed'
               ORDER BY j.rowid""",
        )
        requests = []
        for row in rows:
            if _moment(row["expires"]) <= now:
                continue
            entry = dict(
                requestId=row["id"],
                endpointId=row["endpoint"],
                label=row["label"],
                title=row["title"],
                code=row["code"],
                expiresAt=row["expires"],
            )
            if row["fork_of"] is not None:
                entry["forkOf"] = row["fork_of"]
            requests.append(entry)
        return dict(requests=requests)

    def accept(
        self, principal: Principal, request_id: str, code: str, *, replace: bool = False
    ) -> Object:
        """Make a guest a member once the owner confirms the matching code.

        For a possible fork, ``replace`` retires the endpoint it may be a fork of: it is closed
        and its credential revoked, as a credential revoke does. The fork inherits nothing.
        The retired endpoint keeps its room memberships and any coordinator role, as after a
        revoke, and the owner tidies them up through room management.
        """
        self._owner(principal)
        if not (isinstance(code, str) and code.isascii() and code.isdigit() and len(code) == 6):
            raise invalid()
        now = self.clock()
        expired = False
        retired = None
        with self.store.write():
            row = self.store.row(
                """SELECT j.*, e.trust, e.presence, e.fork_of FROM join_requests AS j
                   JOIN endpoints AS e ON e.id = j.endpoint WHERE j.id = ?""",
                request_id,
            )
            if (
                row is None
                or row["state"] != "pending"
                or row["trust"] != GUEST
                or row["presence"] == "closed"
            ):
                raise missing()
            if _moment(row["expires"]) <= now:
                self._settle(request_id, "expired", now)
                expired = True
            else:
                if not hmac.compare_digest(code, row["code"]):
                    raise invalid()
                if replace and row["fork_of"] is None:
                    raise invalid()
                endpoint = row["endpoint"]
                self.store.run(
                    "UPDATE endpoints SET trust = 'member', attested_by = ? WHERE id = ?",
                    OWNER_ATTESTER,
                    endpoint,
                )
                self._settle(request_id, "accepted", now)
                self.store.audit(principal.endpoint_id, "join-accepted", endpoint)
                if replace:
                    retired = row["fork_of"]
                    self.store.run("UPDATE endpoints SET presence = 'closed' WHERE id = ?", retired)
                    self.store.fence_credential(retired, None)
                    self.store.audit(principal.endpoint_id, "endpoint-replaced", retired)
        if expired:
            raise missing()
        if retired is not None:
            self.store.sync_credential(retired, None)
        return self.describe(row["endpoint"])

    # Standing trust

    def standing_trust(self, principal: Principal) -> Object:
        self._owner(principal)
        rows = self.store.rows("SELECT label FROM standing_trust ORDER BY label")
        return dict(labels=[row["label"] for row in rows])

    def set_standing_trust(self, principal: Principal, label: str, *, enabled: bool) -> Object:
        """The owner's preference: accept every new endpoint with this label."""
        self._owner(principal)
        label = _text(label, LABEL_LIMIT)
        with self.store.write():
            if enabled:
                self.store.run(
                    "INSERT INTO standing_trust VALUES (?, ?) ON CONFLICT(label) DO NOTHING",
                    label,
                    _stamp(self.clock()),
                )
            else:
                self.store.run("DELETE FROM standing_trust WHERE label = ?", label)
            self.store.audit(
                principal.endpoint_id,
                "standing-trust-set" if enabled else "standing-trust-cleared",
                label,
            )
        return self.standing_trust(principal)

    # Verification

    def insert_started(self, endpoint: str, *, provider: str, label: str, scope: str) -> None:
        """Record a session endpoint the core starts. Runs in the caller's transaction."""
        provider, label = _provider(provider), _text(label, LABEL_LIMIT)
        self.store.run(
            """INSERT INTO endpoints(id, label, trust, attested_by, scope)
               VALUES (?, ?, 'verified', ?, ?)""",
            identifier(endpoint),
            label,
            provider,
            scope,
        )
        self._record(endpoint, provider, {"origin": "started"})

    def _record(self, endpoint: str, attester: str, evidence: Any) -> None:
        self.store.run(
            "INSERT INTO attestations(endpoint, attester, evidence, recorded) VALUES (?, ?, ?, ?)",
            endpoint,
            attester,
            encode(evidence).decode("utf-8"),
            _stamp(self.clock()),
        )

    def attestation_request(self, endpoint: str) -> Object | None:
        """The ``identity/attest`` parameters, or None if the endpoint cannot be attested."""
        row = self.store.row("SELECT * FROM endpoints WHERE id = ?", endpoint)
        if (
            row is None
            or row["trust"] == OWNER
            or row["presence"] == "closed"
            or row["host_ref"] is None
            or (row["trust"] == GUEST and self._live(row["fork_of"]))
        ):
            # A possible fork of a live endpoint presents its parent's host reference, so a
            # provider cannot tell them apart. The owner's fork prompt decides it instead.
            return None
        return dict(
            endpoint=dict(
                address=endpoint,
                label=row["label"],
                title=row["title"],
                hostRef=row["host_ref"],
            )
        )

    def _live(self, endpoint: str | None) -> bool:
        return endpoint is not None and (
            self.store.row(
                """SELECT 1 FROM endpoints AS e JOIN credential_grants AS g ON g.endpoint = e.id
                   WHERE e.id = ? AND e.presence <> 'closed' AND g.verifier IS NOT NULL""",
                endpoint,
            )
            is not None
        )

    def record_attestation(
        self, endpoint: str, attester: Attester, request: Object, reply: object
    ) -> bool:
        """Verify the endpoint if the provider's reply says so and nothing changed meanwhile."""
        provider, label = _provider(attester.provider_id), _text(attester.label, LABEL_LIMIT)
        if not isinstance(reply, dict) or reply.get("verified") is not True:
            return False
        # The contract requires an evidence object with a verified answer.
        evidence = reply.get("evidence")
        if not isinstance(evidence, dict):
            return False
        try:
            size = len(encode(evidence))
        except (TypeError, ValueError):
            return False
        if size > EVIDENCE_LIMIT:
            return False
        with self.store.write():
            if self.attestation_request(endpoint) != request:
                return False
            row = self.store.row("SELECT trust, attested_by FROM endpoints WHERE id = ?", endpoint)
            assert row is not None
            # Another provider's verification is never taken over.
            if row["trust"] == VERIFIED and row["attested_by"] != provider:
                return False
            self.store.run(
                """UPDATE endpoints SET trust = 'verified', attested_by = ?, label = ?
                   WHERE id = ?""",
                provider,
                label,
                endpoint,
            )
            if row["trust"] != VERIFIED:
                # Mail it received before it was verified is never woken.
                self.store.run(WAKE_MARK_RAISE, endpoint, endpoint)
            self._record(endpoint, provider, evidence)
            pending = self.store.row(
                "SELECT id FROM join_requests WHERE endpoint = ? AND state = 'pending'", endpoint
            )
            if pending is not None:
                self._settle(pending["id"], "superseded", self.clock())
            self.store.audit(None, "endpoint-attested", endpoint)
        return True

    def attest(self, endpoint: str, attester: Attester) -> bool:
        """Ask a provider to attest an endpoint. Call without holding the store's lock."""
        with self.store.condition:
            request = self.attestation_request(endpoint)
        if request is None:
            return False
        reply = attester.attest(json.loads(encode(request)))
        with self.store.condition:
            return self.record_attestation(endpoint, attester, request, reply)

    def attestations(self, endpoint: str) -> list[Object]:
        return [
            dict(attester=row["attester"], evidence=json.loads(row["evidence"]), at=row["recorded"])
            for row in self.store.rows(
                "SELECT * FROM attestations WHERE endpoint = ? ORDER BY serial", endpoint
            )
        ]

    # Presence and display

    def set_presence(self, endpoint: str, presence: str) -> None:
        """Record what the core observes, such as Away when a session's program is gone."""
        if presence not in _SETTABLE_PRESENCE:
            raise invalid()
        with self.store.write():
            row = self.store.row("SELECT presence FROM endpoints WHERE id = ?", endpoint)
            if row is None or row["presence"] == "closed":
                raise missing()
            self.store.run("UPDATE endpoints SET presence = ? WHERE id = ?", presence, endpoint)

    def _entries(self, where: str, *values: object) -> list[Object]:
        rows = self.store.rows(
            f"""SELECT e.*, (SELECT s.state FROM sessions AS s WHERE s.endpoint = e.id
                             ORDER BY s.rowid DESC LIMIT 1) AS session_state
                FROM endpoints AS e WHERE {where} ORDER BY e.rowid""",
            *values,
        )
        entries = []
        for row in rows:
            presence = row["presence"]
            if presence != "closed" and row["session_state"] is not None:
                presence = _SESSION_PRESENCE.get(row["session_state"], "ready")
            entry = dict(
                endpointId=row["id"],
                label=row["label"],
                title=row["title"],
                trust=row["trust"],
                presence=presence,
            )
            if row["attested_by"]:
                entry["attestedBy"] = row["attested_by"]
            if row["fork_of"] is not None:
                entry["forkOf"] = row["fork_of"]
            entries.append(entry)
        return entries

    def describe(self, endpoint: str) -> Object:
        """One endpoint's label, trust level, attester and presence, for display."""
        entries = self._entries("e.id = ?", endpoint)
        if not entries:
            raise missing()
        return entries[0]

    def directory(self, principal: Principal) -> Object:
        """Every endpoint that is not closed. Guests and scoped endpoints may not read it."""
        if principal.guest or principal.scope is not None:
            raise forbidden()
        # Filter on the presence shown, which follows the session where there is one.
        entries = self._entries("e.presence <> 'closed'")
        return dict(endpoints=[entry for entry in entries if entry["presence"] != "closed"])
