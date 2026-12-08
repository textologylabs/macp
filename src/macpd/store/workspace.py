"""Trusted workspace bootstrap. Credentials never enter the SQLite store."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import uuid4

from macpd.receipts import HOLD_SCHEMA
from macpd.rooms.schema import COORDINATION_BACKFILL, COORDINATION_SCHEMA, RESPONSE_ACCESS_BACKFILL

from .connector_schema import CONNECTOR_SCHEMA, MANAGED_RUNTIME_SCHEMA, MANAGED_RUNTIME_TABLES
from .private import private_directory, private_open, read_private, replace_private, writer_lock
from .schema import SCHEMA, SCHEMA_VERSION
from .wire import encode, identifier


@dataclass(frozen=True)
class EndpointSeed:
    endpoint_id: str
    consumer_id: str
    trust: Literal["owner", "member", "guest"]
    addressed_only: bool = False
    guided: bool = True
    scope: str | None = None
    label: str | None = None  # Free text. Defaults to the endpoint ID.


@dataclass(frozen=True)
class WorkspaceSeed:
    human: EndpointSeed = EndpointSeed("human", "human-desktop", "owner")
    agents: tuple[EndpointSeed, ...] = (
        EndpointSeed("agent-one", "agent-one-adapter", "member", addressed_only=True),
        EndpointSeed("agent-two", "agent-two-adapter", "member", addressed_only=True),
    )
    room_id: str = "sample-room"
    topic_id: str = "general"
    room_name: str = "Sample room"


@dataclass(frozen=True)
class EndpointCredential:
    endpoint_id: str
    consumer_id: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Workspace:
    path: Path
    workspace_id: str
    room_id: str
    topic_id: str
    human: EndpointCredential
    agents: tuple[EndpointCredential, ...]


class IncompatibleStoreError(RuntimeError):
    """The local schema is unreadable by this build."""


def verifier(token: str) -> str:
    return hashlib.sha256(b"macpd-bearer-v3\0" + token.encode("ascii")).hexdigest()


def _schema_version(database: sqlite3.Connection) -> int:
    return int(database.execute("PRAGMA user_version").fetchone()[0])


def _apply_schema(database: sqlite3.Connection, script: str) -> None:
    # executescript commits any active transaction before applying its input.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            database.execute(statement)
            statement = ""


def _upgrade(database: sqlite3.Connection) -> None:
    database.execute("BEGIN IMMEDIATE")
    try:
        # Another opener may have finished while this one waited for the writer lock.
        version = _schema_version(database)
        if version == SCHEMA_VERSION:
            database.commit()
            return
        if not 1 <= version < SCHEMA_VERSION:
            raise IncompatibleStoreError("This workspace uses an unsupported storage schema.")
        if version == 1:
            _apply_schema(database, COORDINATION_SCHEMA + COORDINATION_BACKFILL)
        elif version == 2:
            _apply_schema(database, RESPONSE_ACCESS_BACKFILL)
        if version < 3:
            _apply_schema(database, HOLD_SCHEMA)
        _apply_schema(database, CONNECTOR_SCHEMA)
        database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        database.commit()
    except BaseException:
        database.rollback()
        raise


def _managed_runtime_missing(database: sqlite3.Connection) -> bool:
    marks = ", ".join("?" for _ in MANAGED_RUNTIME_TABLES)
    count = database.execute(
        f"SELECT COUNT(*) FROM sqlite_schema WHERE type = 'table' AND name IN ({marks})",
        MANAGED_RUNTIME_TABLES,
    ).fetchone()[0]
    return int(count) != len(MANAGED_RUNTIME_TABLES)


def _ensure_managed_runtime(database: sqlite3.Connection) -> None:
    if not _managed_runtime_missing(database):
        return
    database.execute("BEGIN IMMEDIATE")
    try:
        if _managed_runtime_missing(database):
            _apply_schema(database, MANAGED_RUNTIME_SCHEMA)
        database.commit()
    except BaseException:
        database.rollback()
        raise


def connect(home: Path, *, initialize: bool = False) -> sqlite3.Connection:
    path = home / "messages.db"
    os.close(private_open(path, os.O_RDWR | (os.O_CREAT if initialize else 0)))
    for artifact in (home / "messages.db-wal", home / "messages.db-shm"):
        try:
            os.close(private_open(artifact, os.O_RDONLY))
        except FileNotFoundError:
            pass
    database = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    database.row_factory = sqlite3.Row
    try:
        version = _schema_version(database)
        if not 1 <= version <= SCHEMA_VERSION and not (
            version == 0
            and initialize
            and database.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None
        ):
            raise IncompatibleStoreError("This workspace uses an unsupported storage schema.")
        if version >= 1 and "trust" not in {
            row["name"] for row in database.execute("PRAGMA table_info(endpoints)")
        }:
            # v3 starts fresh: a store from before open registration has no upgrade path.
            raise IncompatibleStoreError("This workspace uses an unsupported storage schema.")
        if database.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise OSError("WAL is unavailable for this workspace")
        database.execute("PRAGMA synchronous=FULL")
        database.execute("PRAGMA foreign_keys=ON")
        if 1 <= version < SCHEMA_VERSION:
            _upgrade(database)
        elif version == SCHEMA_VERSION:
            _ensure_managed_runtime(database)
        return database
    except BaseException:
        database.close()
        raise


def load_credentials(home: Path) -> dict[str, str]:
    try:
        payload = json.loads(read_private(home / "credentials.json"))
    except FileNotFoundError:
        return {}
    if not isinstance(payload, dict) or not all(
        isinstance(key, str) and isinstance(value, str) and value.isascii()
        for key, value in payload.items()
    ):
        raise ValueError("Invalid private credential store")
    return payload


def save_credentials(home: Path, credentials: dict[str, str]) -> None:
    replace_private(home / "credentials.json", encode(credentials))


def _seed(database: sqlite3.Connection, seed: WorkspaceSeed, tokens: dict[str, str]) -> None:
    for endpoint in (seed.human, *seed.agents):
        database.execute(
            """INSERT INTO endpoints(id, label, trust, attested_by, addressed_only, guided, scope)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                identifier(endpoint.endpoint_id),
                endpoint.label or endpoint.endpoint_id,
                endpoint.trust,
                "owner" if endpoint.trust == "member" else "",
                endpoint.addressed_only,
                endpoint.guided,
                endpoint.scope,
            ),
        )
    database.executemany(
        "INSERT INTO credential_grants VALUES (?, 1, ?)",
        ((endpoint, verifier(token)) for endpoint, token in tokens.items()),
    )
    database.execute(
        "INSERT INTO conversations(id, kind, name, coordinator) VALUES (?, 'room', ?, ?)",
        (identifier(seed.room_id), seed.room_name, seed.human.endpoint_id),
    )
    database.execute(
        "INSERT INTO topics(id, conversation) VALUES (?, ?)",
        (identifier(seed.topic_id), seed.room_id),
    )
    for endpoint in (seed.human, *seed.agents):
        database.execute(
            "INSERT INTO membership VALUES (?, ?, 1, 1, 1, ?)",
            (seed.room_id, endpoint.endpoint_id, endpoint.trust == "owner"),
        )
        database.execute(
            "INSERT INTO room_membership_epochs(room, endpoint, epoch, joined) VALUES (?, ?, 1, 1)",
            (seed.room_id, endpoint.endpoint_id),
        )
        database.execute(
            "INSERT INTO consumers(id, endpoint, scope, lease) VALUES (?, ?, ?, ?)",
            (identifier(endpoint.consumer_id), endpoint.endpoint_id, endpoint.scope, uuid4().hex),
        )
    database.executemany(
        "INSERT INTO metadata VALUES (?, ?)",
        (
            ("workspace", str(uuid4())),
            ("room", seed.room_id),
            ("topic", seed.topic_id),
            ("human", seed.human.endpoint_id),
            ("agents", json.dumps([endpoint.endpoint_id for endpoint in seed.agents])),
        ),
    )


def bootstrap_workspace(path: str | Path, *, seed: WorkspaceSeed | None = None) -> Workspace:
    """Create or open private preview state while the service is stopped."""
    home = private_directory(path)
    with writer_lock(home):
        database = connect(home, initialize=True)
        try:
            if _schema_version(database) == 0:
                seed = seed or WorkspaceSeed()
                if seed.human.trust != "owner" or any(
                    agent.trust not in ("member", "guest") for agent in seed.agents
                ):
                    raise ValueError("Invalid endpoint roles")
                if not 1 <= len(seed.room_name) <= 128:
                    raise ValueError("Invalid room name")
                seed.room_name.encode("utf-8")
                tokens = {
                    endpoint.endpoint_id: secrets.token_urlsafe(32)
                    for endpoint in (seed.human, *seed.agents)
                }
                database.execute("BEGIN IMMEDIATE")
                try:
                    _apply_schema(database, SCHEMA)
                    _seed(database, seed, tokens)
                    save_credentials(home, tokens)
                    database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    database.commit()
                except BaseException:
                    database.rollback()
                    raise
            metadata = dict(database.execute("SELECT key, value FROM metadata"))
            values = load_credentials(home)
            tokens = {
                endpoint: values[endpoint]
                for endpoint, expected in database.execute(
                    "SELECT endpoint, verifier FROM credential_grants WHERE verifier IS NOT NULL"
                )
                if endpoint in values and hmac.compare_digest(verifier(values[endpoint]), expected)
            }
            consumers = dict(
                database.execute("SELECT endpoint, id FROM consumers ORDER BY id DESC")
            )
            human = metadata["human"]
            agents = json.loads(metadata["agents"])
            return Workspace(
                home,
                metadata["workspace"],
                metadata["room"],
                metadata["topic"],
                EndpointCredential(human, consumers[human], tokens.get(human, "")),
                tuple(
                    EndpointCredential(agent, consumers[agent], tokens.get(agent, ""))
                    for agent in agents
                ),
            )
        finally:
            database.close()
