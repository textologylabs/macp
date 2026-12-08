"""Local store layout and schema version."""

from macpd.receipts import HOLD_SCHEMA
from macpd.rooms.schema import COORDINATION_SCHEMA

from .connector_schema import CONNECTOR_SCHEMA

SCHEMA_VERSION = 4

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS endpoints (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', host_ref TEXT,
    trust TEXT NOT NULL CHECK(trust IN ('owner', 'verified', 'member', 'guest')),
    attested_by TEXT NOT NULL DEFAULT '', fork_of TEXT REFERENCES endpoints(id),
    presence TEXT NOT NULL DEFAULT 'ready'
        CHECK(presence IN ('ready', 'working', 'away', 'closed')),
    addressed_only INTEGER NOT NULL DEFAULT 0, guided INTEGER NOT NULL DEFAULT 1, scope TEXT,
    CHECK((trust IN ('verified', 'member')) = (attested_by <> '')),
    CHECK(trust <> 'member' OR attested_by = 'owner'),
    CHECK(trust <> 'verified' OR attested_by <> 'owner')
);
CREATE INDEX IF NOT EXISTS endpoint_host_refs ON endpoints(host_ref) WHERE host_ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS attestations (
    serial INTEGER PRIMARY KEY, endpoint TEXT NOT NULL REFERENCES endpoints(id),
    attester TEXT NOT NULL, evidence TEXT NOT NULL, recorded TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS join_requests (
    id TEXT PRIMARY KEY, endpoint TEXT NOT NULL REFERENCES endpoints(id),
    code TEXT, created TEXT NOT NULL, expires TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK(state IN ('pending', 'accepted', 'expired', 'superseded')),
    settled TEXT, CHECK((state = 'pending') = (code IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS pending_joins ON join_requests(endpoint) WHERE state = 'pending';
CREATE TABLE IF NOT EXISTS standing_trust (
    label TEXT PRIMARY KEY, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credential_grants (
    endpoint TEXT PRIMARY KEY REFERENCES endpoints(id),
    generation INTEGER NOT NULL, verifier TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('room', 'direct')),
    name TEXT NOT NULL, coordinator TEXT REFERENCES endpoints(id),
    state TEXT NOT NULL DEFAULT 'open', revision INTEGER NOT NULL DEFAULT 1,
    CHECK((kind = 'room') = (coordinator IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS membership (
    conversation TEXT NOT NULL REFERENCES conversations(id),
    endpoint TEXT NOT NULL REFERENCES endpoints(id),
    epoch INTEGER NOT NULL, since INTEGER NOT NULL, active INTEGER NOT NULL,
    manage INTEGER NOT NULL, PRIMARY KEY(conversation, endpoint)
);
CREATE TABLE IF NOT EXISTS topics (
    id TEXT PRIMARY KEY, conversation TEXT NOT NULL REFERENCES conversations(id),
    position INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS messages (
    serial INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
    topic TEXT NOT NULL REFERENCES topics(id), position INTEGER NOT NULL,
    sender TEXT NOT NULL REFERENCES endpoints(id), key TEXT NOT NULL,
    digest TEXT NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL,
    parent TEXT, UNIQUE(sender, key), UNIQUE(topic, position), UNIQUE(topic, id),
    FOREIGN KEY(topic, parent) REFERENCES messages(topic, id)
);
CREATE TABLE IF NOT EXISTS obligations (
    message TEXT NOT NULL REFERENCES messages(id),
    recipient TEXT NOT NULL REFERENCES endpoints(id), epoch INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(message, recipient)
);
CREATE TABLE IF NOT EXISTS inbox (
    endpoint TEXT NOT NULL REFERENCES endpoints(id), position INTEGER NOT NULL,
    id TEXT NOT NULL UNIQUE, message TEXT NOT NULL REFERENCES messages(id), epoch INTEGER NOT NULL,
    PRIMARY KEY(endpoint, position)
);
CREATE TABLE IF NOT EXISTS consumers (
    id TEXT PRIMARY KEY, endpoint TEXT NOT NULL REFERENCES endpoints(id),
    scope TEXT REFERENCES conversations(id), lease TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0, event_position INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS collected (
    consumer TEXT NOT NULL REFERENCES consumers(id), position INTEGER NOT NULL,
    lease TEXT NOT NULL, PRIMARY KEY(consumer, position)
);
CREATE TABLE IF NOT EXISTS events (
    consumer TEXT NOT NULL REFERENCES consumers(id), cursor INTEGER NOT NULL,
    kind TEXT NOT NULL, message TEXT REFERENCES messages(id), epoch INTEGER,
    conversation TEXT REFERENCES conversations(id), subject TEXT REFERENCES endpoints(id),
    subject_epoch INTEGER, PRIMARY KEY(consumer, cursor)
);
CREATE TABLE IF NOT EXISTS external_sources (
    topic TEXT NOT NULL REFERENCES topics(id), id TEXT NOT NULL,
    revision TEXT NOT NULL, text TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(topic, id, revision)
);
CREATE TABLE IF NOT EXISTS seen (
    message TEXT NOT NULL REFERENCES messages(id), revision INTEGER NOT NULL,
    viewer TEXT NOT NULL REFERENCES endpoints(id), epoch INTEGER NOT NULL,
    evidence TEXT NOT NULL, recorded TEXT NOT NULL, PRIMARY KEY(message, revision, viewer)
);
CREATE TABLE IF NOT EXISTS audit (
    serial INTEGER PRIMARY KEY, actor TEXT REFERENCES endpoints(id),
    operation TEXT NOT NULL, resource TEXT NOT NULL, occurred TEXT NOT NULL
);
"""

SCHEMA = BASE_SCHEMA + COORDINATION_SCHEMA + HOLD_SCHEMA + CONNECTOR_SCHEMA
