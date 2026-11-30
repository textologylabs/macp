"""Trusted adapter-side pairing authority and durable delivery journal."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from macpd.store.private import private_directory, private_open

from .discovery import CAPABILITIES

Scope = Literal[
    "collect",
    "receipt",
    "reply",
    "subscription",
    "idle-activation",
    "turn-lookup",
    "resumable-stream",
]
_SCOPES = CAPABILITIES - {"register"}
_Result = TypeVar("_Result")


class AdapterDenied(PermissionError):
    """The proof, scope or current adapter instance could not be authenticated."""


@dataclass(frozen=True)
class HostIdentity:
    provider: str
    installation: str
    conversation: str

    def __post_init__(self) -> None:
        for value in (self.provider, self.installation, self.conversation):
            if not value or len(value.encode("utf-8")) > 1024:
                raise ValueError("Expected a nonempty exact host identifier")


@dataclass(frozen=True)
class HostAttestation:
    identity: HostIdentity
    purpose: str
    subject: str
    value: str
    surface: str
    version: str
    attribution: str
    connected: bool = True


class HostVerifier(Protocol):
    """Authenticate opaque observation data through an independent trusted surface."""

    def __call__(self, proof: bytes, /) -> HostAttestation | None: ...


@dataclass(frozen=True)
class Challenge:
    challenge_id: str
    identity: HostIdentity
    nonce: str = field(repr=False)
    expires_at: float


@dataclass(frozen=True)
class Binding:
    binding_id: str
    identity: HostIdentity
    surface: str
    version: str


@dataclass(frozen=True)
class Lease:
    binding_id: str
    epoch: int
    token: str = field(repr=False)


@dataclass(frozen=True)
class LeaseRotation:
    rotation_id: str
    lease: Lease
    expires_at: float


@dataclass(frozen=True)
class CapabilityChallenge:
    challenge_id: str
    binding_id: str
    identity: HostIdentity
    capability: str
    expires_at: float

    @property
    def expected_value(self) -> str:
        return self.capability


@dataclass(frozen=True)
class CapabilityEvidence:
    capability: str
    identity: HostIdentity
    surface: str
    version: str
    attribution: str
    tested_at: float
    connected: bool


@dataclass(frozen=True)
class SpoolReceipt:
    delivery_id: str
    stored_at: float


@dataclass(frozen=True)
class Wake:
    outcome: str
    host_turn_id: str | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS challenge (
    id TEXT PRIMARY KEY, identity TEXT NOT NULL, nonce_hash TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS binding (
    id TEXT PRIMARY KEY, identity TEXT NOT NULL, surface TEXT NOT NULL, version TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 0, credential TEXT, scopes TEXT, revoked INTEGER NOT NULL DEFAULT 0,
    connected INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS active_identity ON binding(identity) WHERE revoked = 0;
CREATE TABLE IF NOT EXISTS rotation (
    binding TEXT PRIMARY KEY, id TEXT NOT NULL, epoch INTEGER NOT NULL,
    digest TEXT NOT NULL, scopes TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS capability_probe (
    binding TEXT NOT NULL, name TEXT NOT NULL, id TEXT NOT NULL, expires REAL NOT NULL,
    PRIMARY KEY (binding, name)
);
CREATE TABLE IF NOT EXISTS capability (
    binding TEXT NOT NULL, name TEXT NOT NULL, attribution TEXT NOT NULL, tested_at REAL NOT NULL,
    PRIMARY KEY (binding, name)
);
CREATE TABLE IF NOT EXISTS spool (
    binding TEXT NOT NULL, delivery TEXT NOT NULL, payload BLOB, payload_hash TEXT NOT NULL,
    stored_at REAL NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0, handed_off INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (binding, delivery)
);
CREATE TABLE IF NOT EXISTS wake (
    binding TEXT NOT NULL, key TEXT NOT NULL, delivery TEXT NOT NULL,
    outcome TEXT NOT NULL, host_turn TEXT, PRIMARY KEY (binding, key), UNIQUE (binding, delivery)
);
"""


def _hash(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def _identity(identity: HostIdentity) -> str:
    return json.dumps(asdict(identity), sort_keys=True, ensure_ascii=True)


class AdapterRuntime:
    """Only trusted supervisor code may hold the runtime and call control-plane methods."""

    def __init__(
        self,
        private_dir: str | Path,
        verifier: HostVerifier,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        directory = private_directory(private_dir)
        self._path = directory / "adapter-runtime.sqlite3"
        self._verifier = verifier
        self._clock = clock
        # Precreate with restricted mode before SQLite opens the journal.
        os.close(private_open(self._path, os.O_CREAT | os.O_RDWR))
        with closing(sqlite3.connect(self._path)) as db:
            db.execute("PRAGMA secure_delete = ON")
            db.executescript(_SCHEMA)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def challenge(self, identity: HostIdentity, *, ttl: int = 300) -> Challenge:
        if not 1 <= ttl <= 900:
            raise ValueError("Pairing challenge must expire within 15 minutes")
        challenge = Challenge(
            secrets.token_urlsafe(24), identity, secrets.token_urlsafe(32), self._clock() + ttl
        )
        with self._write() as db:
            db.execute("DELETE FROM challenge WHERE expires <= ?", (self._clock(),))
            db.execute(
                "INSERT INTO challenge VALUES (?, ?, ?, ?)",
                (
                    challenge.challenge_id,
                    _identity(identity),
                    _hash(challenge.nonce),
                    challenge.expires_at,
                ),
            )
        return challenge

    def _observe(self, proof: bytes) -> HostAttestation:
        observation = self._verifier(proof)
        if (
            observation is None
            or not observation.connected
            or not observation.surface
            or not observation.version
            or not observation.attribution
        ):
            raise AdapterDenied("Verified native host evidence is required")
        return observation

    def register(self, challenge_id: str, proof: bytes) -> Binding:
        observation = self._observe(proof)
        binding_id = secrets.token_urlsafe(24)
        identity = _identity(observation.identity)
        with self._write() as db:
            consumed = db.execute(
                "DELETE FROM challenge WHERE id = ? AND identity = ? AND nonce_hash = ? AND expires > ?",
                (challenge_id, identity, _hash(observation.value), self._clock()),
            )
            if (
                observation.purpose != "pairing"
                or observation.subject != challenge_id
                or not consumed.rowcount
            ):
                raise AdapterDenied("Pairing observation does not match a live private challenge")
            active = db.execute(
                "SELECT id FROM binding WHERE identity = ? AND revoked = 0", (identity,)
            )
            if active.fetchone() is not None:
                raise AdapterDenied("Conversation already paired")
            db.execute(
                "INSERT INTO binding(id, identity, surface, version) VALUES (?, ?, ?, ?)",
                (binding_id, identity, observation.surface, observation.version),
            )
        return Binding(binding_id, observation.identity, observation.surface, observation.version)

    def active_binding(self, identity: HostIdentity) -> Binding | None:
        """Recover a verified active binding from trusted supervisor state."""
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT id, surface, version FROM binding WHERE identity = ? AND revoked = 0",
                (_identity(identity),),
            ).fetchone()
        if row is None:
            return None
        binding_id, surface, version = row
        return Binding(binding_id, identity, surface, version)

    @staticmethod
    def _binding(db: sqlite3.Connection, binding_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM binding WHERE id = ? AND revoked = 0", (binding_id,)
        ).fetchone()
        if not isinstance(row, sqlite3.Row):
            raise AdapterDenied("Binding unavailable")
        return row

    @classmethod
    def _authorize(cls, db: sqlite3.Connection, lease: Lease, scope: Scope) -> sqlite3.Row:
        row = cls._binding(db, lease.binding_id)
        if (
            row["epoch"] != lease.epoch
            or row["credential"] is None
            or not secrets.compare_digest(row["credential"], _hash(lease.token))
            or scope not in json.loads(row["scopes"])
        ):
            raise AdapterDenied("Adapter instance is fenced or outside its lease scope")
        return row

    def lease(self, binding_id: str, scopes: frozenset[Scope], *, expected_epoch: int) -> Lease:
        """Issue the first owner-authorized lease. Rotation uses verified handoff."""
        if expected_epoch != 0:
            raise AdapterDenied("Use verified rotation for an existing lease")
        if not scopes or not scopes <= _SCOPES:
            raise ValueError("Invalid adapter lease scopes")
        token = secrets.token_urlsafe(32)
        with self._write() as db:
            row = self._binding(db, binding_id)
            if row["epoch"] != expected_epoch:
                raise AdapterDenied("Lease changed concurrently")
            epoch = expected_epoch + 1
            db.execute(
                "UPDATE binding SET epoch = ?, credential = ?, scopes = ? WHERE id = ?",
                (epoch, _hash(token), json.dumps(sorted(scopes)), binding_id),
            )
        return Lease(binding_id, epoch, token)

    def prepare_rotation(
        self, binding_id: str, scopes: frozenset[Scope], *, expected_epoch: int
    ) -> LeaseRotation:
        """Stage successor credentials without disconnecting the current instance."""
        if not scopes or not scopes <= _SCOPES or expected_epoch < 1:
            raise ValueError("Invalid successor scope or epoch")
        rotation_id = secrets.token_urlsafe(32)
        successor = Lease(binding_id, expected_epoch + 1, secrets.token_urlsafe(32))
        expires = self._clock() + 300
        with self._write() as db:
            binding = self._binding(db, binding_id)
            if binding["epoch"] != expected_epoch:
                raise AdapterDenied("Lease changed concurrently")
            db.execute(
                "INSERT OR REPLACE INTO rotation VALUES (?, ?, ?, ?, ?, ?)",
                (
                    binding_id,
                    rotation_id,
                    successor.epoch,
                    _hash(successor.token),
                    json.dumps(sorted(scopes)),
                    expires,
                ),
            )
        return LeaseRotation(rotation_id, successor, expires)

    def activate_rotation(self, candidate: LeaseRotation, proof: bytes) -> Lease:
        """Atomically fence the older instance after the successor proves the exact route."""
        observation = self._observe(proof)
        lease = candidate.lease
        with self._write() as db:
            binding = self._binding(db, lease.binding_id)
            if (
                not self._matches(binding, observation)
                or observation.purpose != "rotation"
                or observation.subject != candidate.rotation_id
                or observation.value != lease.binding_id
            ):
                raise AdapterDenied("Successor observation did not match this binding")
            row = db.execute(
                "SELECT * FROM rotation WHERE binding = ?", (lease.binding_id,)
            ).fetchone()
            digest = _hash(lease.token)
            if (
                row is None
                or row["id"] != candidate.rotation_id
                or row["epoch"] != lease.epoch
                or not secrets.compare_digest(row["digest"], digest)
            ):
                raise AdapterDenied("Successor was replaced")
            if binding["epoch"] == lease.epoch and binding["credential"] == digest:
                return lease
            if binding["epoch"] + 1 != lease.epoch or row["expires"] <= self._clock():
                raise AdapterDenied("Successor challenge is stale")
            db.execute(
                "UPDATE binding SET epoch = ?, credential = ?, scopes = ? WHERE id = ?",
                (lease.epoch, digest, row["scopes"], lease.binding_id),
            )
        return lease

    def authorize(self, lease: Lease, scope: Scope) -> HostIdentity:
        """Resolve a current lease to the exact native destination."""
        with self._write() as db:
            return HostIdentity(**json.loads(self._authorize(db, lease, scope)["identity"]))

    def revoke(self, binding_id: str) -> None:
        """Fence all operations. Retain delivery IDs and remove retained payloads."""
        with self._write() as db:
            db.execute(
                "UPDATE binding SET revoked = 1, credential = NULL, scopes = NULL WHERE id = ?",
                (binding_id,),
            )
            db.execute("UPDATE spool SET payload = NULL WHERE binding = ?", (binding_id,))
            db.execute("DELETE FROM rotation WHERE binding = ?", (binding_id,))
            db.execute("DELETE FROM capability_probe WHERE binding = ?", (binding_id,))

    def store(self, lease: Lease, delivery_id: str, payload: bytes) -> SpoolReceipt:
        """Return the first receipt only after durable storage, including on redelivery."""
        if not delivery_id or len(payload) > 1024 * 1024:
            raise ValueError("Invalid delivery")
        digest = _hash(payload)
        with self._write() as db:
            self._authorize(db, lease, "collect")
            db.execute(
                "INSERT OR IGNORE INTO spool (binding, delivery, payload, payload_hash, stored_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (lease.binding_id, delivery_id, payload, digest, self._clock()),
            )
            row = db.execute(
                "SELECT payload_hash, stored_at FROM spool WHERE binding = ? AND delivery = ?",
                (lease.binding_id, delivery_id),
            ).fetchone()
            if row["payload_hash"] != digest:
                raise ValueError("Delivery ID reused with different bytes")
            return SpoolReceipt(delivery_id, row["stored_at"])

    def pending_receipts(self, lease: Lease, *, limit: int = 100) -> tuple[SpoolReceipt, ...]:
        if not 1 <= limit <= 100:
            raise ValueError("Invalid spool page size")
        with self._write() as db:
            self._authorize(db, lease, "receipt")
            rows = db.execute(
                "SELECT delivery, stored_at FROM spool WHERE binding = ? AND acknowledged = 0 "
                "ORDER BY rowid LIMIT ?",
                (lease.binding_id, limit),
            )
            return tuple(SpoolReceipt(*row) for row in rows)

    def pending_deliveries(
        self,
        lease: Lease,
        *,
        authorize_delivery: Callable[[HostIdentity, str], bool],
        limit: int = 100,
    ) -> tuple[tuple[str, bytes], ...]:
        """Read only deliveries that still pass the trusted broker's entitlement check."""
        if not 1 <= limit <= 100:
            raise ValueError("Invalid spool page size")
        with self._write() as db:
            binding = self._authorize(db, lease, "collect")
            identity = HostIdentity(**json.loads(binding["identity"]))
            rows = db.execute(
                "SELECT delivery, payload FROM spool WHERE binding = ? AND handed_off = 0 "
                "ORDER BY rowid LIMIT ?",
                (lease.binding_id, limit),
            )
            result = []
            for row in rows:
                delivery = row["delivery"]
                if authorize_delivery(identity, delivery):
                    result.append((delivery, row["payload"]))
                else:
                    # A denied original delivery epoch cannot regain access on rejoin.
                    db.execute(
                        "UPDATE spool SET payload = NULL, handed_off = 1 "
                        "WHERE binding = ? AND delivery = ?",
                        (lease.binding_id, delivery),
                    )
            return tuple(result)

    def publish_reply(
        self,
        lease: Lease,
        operation_key: str,
        payload: bytes,
        proof: bytes,
        *,
        publish: Callable[[HostIdentity, str, bytes], _Result],
    ) -> _Result:
        """Publish verified native agent bytes through the daemon's idempotent writer."""
        if not operation_key or len(payload) > 1024 * 1024:
            raise ValueError("Invalid reply")
        observation = self._observe(proof)
        with self._write() as db:
            binding = self._authorize(db, lease, "reply")
            if (
                not self._matches(binding, observation)
                or observation.purpose != "reply"
                or observation.subject != operation_key
                or observation.value != _hash(payload)
            ):
                raise AdapterDenied("Reply bytes do not match verified native provenance")
            return publish(observation.identity, operation_key, payload)

    def acknowledge(self, lease: Lease, delivery_id: str) -> None:
        """Record the daemon receipt confirmation, including a repeated response."""
        self._mark(lease, delivery_id, "acknowledged", "receipt")

    def hand_off(self, lease: Lease, delivery_id: str) -> None:
        """Record recoverable native handoff after the trusted caller checks current access."""
        self._mark(lease, delivery_id, "handed_off", "collect")

    def _mark(
        self,
        lease: Lease,
        delivery_id: str,
        column: Literal["acknowledged", "handed_off"],
        scope: Scope,
    ) -> None:
        with self._write() as db:
            self._authorize(db, lease, scope)
            if not db.execute(
                f"UPDATE spool SET {column} = 1 WHERE binding = ? AND delivery = ?",
                (lease.binding_id, delivery_id),
            ).rowcount:
                raise AdapterDenied("Delivery unavailable")
            db.execute(
                "UPDATE spool SET payload = NULL "
                "WHERE binding = ? AND delivery = ? AND acknowledged = 1 AND handed_off = 1",
                (lease.binding_id, delivery_id),
            )

    @staticmethod
    def _matches(row: sqlite3.Row, observation: HostAttestation) -> bool:
        return (
            _identity(observation.identity) == row["identity"]
            and observation.surface == str(row["surface"])
            and observation.version == str(row["version"])
        )

    def capability_challenge(self, binding_id: str, capability: str) -> CapabilityChallenge:
        if capability not in CAPABILITIES:
            raise ValueError("Unknown adapter capability")
        challenge_id = secrets.token_urlsafe(32)
        expires_at = self._clock() + 300
        with self._write() as db:
            binding = self._binding(db, binding_id)
            identity = HostIdentity(**json.loads(binding["identity"]))
            db.execute(
                "INSERT OR REPLACE INTO capability_probe VALUES (?, ?, ?, ?)",
                (binding_id, capability, challenge_id, expires_at),
            )
        return CapabilityChallenge(challenge_id, binding_id, identity, capability, expires_at)

    def record_capability(self, challenge: CapabilityChallenge, proof: bytes) -> None:
        """Record evidence from a supervisor-authorized capability fixture."""
        observation = self._observe(proof)
        with self._write() as db:
            row = self._binding(db, challenge.binding_id)
            if (
                not self._matches(row, observation)
                or observation.purpose != "capability"
                or observation.subject != challenge.challenge_id
                or observation.value != challenge.capability
            ):
                raise AdapterDenied("Capability evidence is outside the binding")
            if not db.execute(
                "DELETE FROM capability_probe WHERE binding = ? AND name = ? AND id = ? AND expires > ?",
                (challenge.binding_id, challenge.capability, challenge.challenge_id, self._clock()),
            ).rowcount:
                raise AdapterDenied("Capability challenge expired or was already consumed")
            db.execute(
                "INSERT OR REPLACE INTO capability VALUES (?, ?, ?, ?)",
                (
                    challenge.binding_id,
                    challenge.capability,
                    observation.attribution,
                    self._clock(),
                ),
            )

    def capability_evidence(self, binding_id: str) -> tuple[CapabilityEvidence, ...]:
        with self._write() as db:
            binding = self._binding(db, binding_id)
            rows = db.execute(
                "SELECT * FROM capability WHERE binding = ? ORDER BY name", (binding_id,)
            )
            identity = HostIdentity(**json.loads(binding["identity"]))
            return tuple(
                CapabilityEvidence(
                    row["name"],
                    identity,
                    binding["surface"],
                    binding["version"],
                    row["attribution"],
                    row["tested_at"],
                    bool(binding["connected"]),
                )
                for row in rows
            )

    def observe_host(self, binding_id: str, *, surface: str, version: str, connected: bool) -> None:
        """Update trusted connectivity. Material changes suspend previously tested capabilities."""
        with self._write() as db:
            row = self._binding(db, binding_id)
            if (row["surface"], row["version"]) != (surface, version):
                db.execute("DELETE FROM capability WHERE binding = ?", (binding_id,))
                db.execute("DELETE FROM capability_probe WHERE binding = ?", (binding_id,))
            db.execute(
                "UPDATE binding SET surface = ?, version = ?, connected = ? WHERE id = ?",
                (surface, version, connected, binding_id),
            )

    def begin_wake(
        self,
        lease: Lease,
        delivery_id: str,
        key: str,
        *,
        authorize_activation: Callable[[HostIdentity, str, str], bool],
    ) -> tuple[Wake, bool]:
        """Claim one invocation after broker authorization and durable budget reservation.

        A true flag permits the trusted caller to attempt the host call once. The durable
        state is already unknown if it crashes, including before the call reaches the host.
        The broker callback must reserve idempotently by key and must not reenter this runtime.
        """
        if not key:
            raise ValueError("Expected a durable activation key")
        with self._write() as db:
            row = self._authorize(db, lease, "idle-activation")
            existing = db.execute(
                "SELECT * FROM wake WHERE binding = ? AND (key = ? OR delivery = ?)",
                (lease.binding_id, key, delivery_id),
            ).fetchall()
            if existing:
                if len(existing) != 1 or (existing[0]["key"], existing[0]["delivery"]) != (
                    key,
                    delivery_id,
                ):
                    raise ValueError("Wake key or delivery already used")
                return Wake(existing[0]["outcome"], existing[0]["host_turn"]), False
            evidence = db.execute(
                "SELECT 1 FROM capability WHERE binding = ? AND name = 'idle-activation'",
                (lease.binding_id,),
            ).fetchone()
            delivery = db.execute(
                "SELECT 1 FROM spool WHERE binding = ? AND delivery = ?",
                (lease.binding_id, delivery_id),
            ).fetchone()
            if delivery is None:
                raise AdapterDenied("Delivery unavailable")
            if not row["connected"] or evidence is None:
                return Wake("pull-on-resume"), False
            identity = HostIdentity(**json.loads(row["identity"]))
            if not authorize_activation(identity, delivery_id, key):
                return Wake("pull-on-resume"), False
            db.execute(
                "INSERT INTO wake VALUES (?, ?, ?, 'unknown', NULL)",
                (lease.binding_id, key, delivery_id),
            )
            return Wake("unknown"), True

    def confirm_wake(self, lease: Lease, key: str, proof: bytes) -> Wake:
        """Reconcile an ambiguous activation using independently verified native turn evidence."""
        observation = self._observe(proof)
        with self._write() as db:
            binding = self._authorize(db, lease, "idle-activation")
            row = db.execute(
                "SELECT host_turn FROM wake WHERE binding = ? AND key = ?",
                (lease.binding_id, key),
            ).fetchone()
            if (
                row is None
                or not self._matches(binding, observation)
                or observation.purpose != "wake"
                or observation.subject != key
                or not observation.value
                or row["host_turn"] not in (None, observation.value)
            ):
                raise AdapterDenied("Native turn evidence does not match this activation")
            db.execute(
                "UPDATE wake SET outcome = 'confirmed', host_turn = ? WHERE binding = ? AND key = ?",
                (observation.value, lease.binding_id, key),
            )
            return Wake("confirmed", observation.value)
