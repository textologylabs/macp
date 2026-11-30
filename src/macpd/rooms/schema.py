"""Add coordination state to an existing v3 workspace."""

COORDINATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS room_policy (
    room TEXT PRIMARY KEY REFERENCES conversations(id),
    term INTEGER NOT NULL DEFAULT 1,
    wake_limit INTEGER NOT NULL DEFAULT 0,
    wake_used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS room_membership_epochs (
    room TEXT NOT NULL REFERENCES conversations(id),
    endpoint TEXT NOT NULL REFERENCES endpoints(id),
    epoch INTEGER NOT NULL,
    joined INTEGER NOT NULL,
    left_at INTEGER,
    brief TEXT NOT NULL DEFAULT '',
    scoped_grant INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(room, endpoint, epoch)
);
CREATE TABLE IF NOT EXISTS room_topic_names (
    topic TEXT PRIMARY KEY REFERENCES topics(id), name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS room_actions (
    actor TEXT NOT NULL REFERENCES endpoints(id), key TEXT NOT NULL,
    room TEXT NOT NULL REFERENCES conversations(id), epoch INTEGER NOT NULL,
    digest TEXT NOT NULL, PRIMARY KEY(actor, key)
);
CREATE TABLE IF NOT EXISTS room_authority_audit (
    room TEXT NOT NULL REFERENCES conversations(id), term INTEGER NOT NULL,
    actor TEXT NOT NULL REFERENCES endpoints(id), previous TEXT NOT NULL REFERENCES endpoints(id),
    replacement TEXT NOT NULL REFERENCES endpoints(id), reason TEXT, occurred TEXT NOT NULL,
    PRIMARY KEY(room, term)
);
CREATE TABLE IF NOT EXISTS request_details (
    id TEXT PRIMARY KEY, message TEXT NOT NULL, recipient TEXT NOT NULL,
    requester_epoch INTEGER NOT NULL, parent_request TEXT REFERENCES request_details(id),
    resolution_message TEXT REFERENCES messages(id), reason TEXT, resolved TEXT,
    UNIQUE(message, recipient),
    FOREIGN KEY(message, recipient) REFERENCES obligations(message, recipient)
);
CREATE TABLE IF NOT EXISTS request_evidence (
    serial INTEGER PRIMARY KEY, request TEXT NOT NULL REFERENCES request_details(id),
    actor TEXT NOT NULL REFERENCES endpoints(id), kind TEXT NOT NULL,
    text TEXT, occurred TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_actions (
    actor TEXT NOT NULL REFERENCES endpoints(id), key TEXT NOT NULL,
    request TEXT NOT NULL REFERENCES request_details(id), epoch INTEGER NOT NULL,
    digest TEXT NOT NULL, PRIMARY KEY(actor, key)
);
CREATE TABLE IF NOT EXISTS room_fork_sources (
    message TEXT NOT NULL REFERENCES messages(id), source_topic TEXT NOT NULL REFERENCES topics(id),
    source_id TEXT NOT NULL, revision TEXT NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY(message, source_id, revision, kind)
);
CREATE TABLE IF NOT EXISTS optional_slots (
    message TEXT PRIMARY KEY REFERENCES messages(id), topic TEXT NOT NULL REFERENCES topics(id),
    state TEXT NOT NULL, answer TEXT REFERENCES messages(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS optional_open_by_topic ON optional_slots(topic) WHERE state = 'open';
CREATE TABLE IF NOT EXISTS room_wakes (
    request TEXT PRIMARY KEY REFERENCES request_details(id),
    room TEXT NOT NULL REFERENCES conversations(id),
    endpoint TEXT NOT NULL REFERENCES endpoints(id), epoch INTEGER NOT NULL,
    state TEXT NOT NULL, started TEXT
);
CREATE INDEX IF NOT EXISTS room_wakes_by_endpoint ON room_wakes(endpoint, room, state);
"""

COORDINATION_BACKFILL = """
INSERT INTO room_membership_epochs(room, endpoint, epoch, joined, left_at)
SELECT m.conversation, m.endpoint, m.epoch, m.since, CASE WHEN m.active = 0 THEN
    (SELECT COALESCE(MAX(serial), 0) + 1 FROM messages) END
FROM membership AS m JOIN conversations AS c ON c.id = m.conversation WHERE c.kind = 'room'
ON CONFLICT(room, endpoint, epoch) DO NOTHING;
INSERT INTO request_details(id, message, recipient, requester_epoch)
SELECT lower(hex(randomblob(16))), o.message, o.recipient,
       CASE WHEN member.since <= m.serial THEN member.epoch ELSE 0 END
FROM obligations AS o JOIN messages AS m ON m.id = o.message JOIN topics AS t ON t.id = m.topic
JOIN membership AS member ON member.conversation = t.conversation AND member.endpoint = m.sender
WHERE NOT EXISTS (SELECT 1 FROM request_details AS existing
                  WHERE existing.message = o.message AND existing.recipient = o.recipient);
WITH RECURSIVE external_chain(message, source_topic, source_id, revision) AS (
    SELECT m.id, m.topic, json_extract(m.payload, '$.sourceAnchor.source.sourceId'),
           json_extract(m.payload, '$.sourceAnchor.source.revision')
    FROM messages AS m JOIN topics AS t ON t.id = m.topic JOIN conversations AS c ON c.id = t.conversation
    WHERE json_extract(m.payload, '$.sourceAnchor.source.kind') = 'external'
      AND (m.parent IS NOT NULL OR c.kind = 'direct')
    UNION
    SELECT child.id, chain.source_topic, chain.source_id, chain.revision
    FROM messages AS child JOIN external_chain AS chain ON child.parent = chain.message
)
INSERT INTO room_fork_sources(message, source_topic, source_id, revision, kind)
SELECT message, source_topic, source_id, revision, 'external' FROM external_chain WHERE true
ON CONFLICT(message, source_id, revision, kind) DO NOTHING;
"""

# Schema 2 stripped expectedVersion from stored posts. Apply parent access to every
# persisted room reply so a branch cannot become a visible root on a later membership epoch.
RESPONSE_ACCESS_BACKFILL = """
WITH RECURSIVE protected_messages(message, parent) AS (
    SELECT reply.id, reply.parent FROM messages AS reply
    JOIN topics AS t ON t.id = reply.topic JOIN conversations AS c ON c.id = t.conversation
    WHERE c.kind = 'room' AND reply.parent IS NOT NULL
), dependencies(message, source_topic, source_id, revision, kind) AS (
    SELECT reply.message, parent.topic, parent.id,
           CAST(json_extract(parent.payload, '$.revision') AS TEXT), 'message'
    FROM protected_messages AS reply JOIN messages AS parent ON parent.id = reply.parent
    UNION
    SELECT reply.message, existing.source_topic, existing.source_id, existing.revision, existing.kind
    FROM protected_messages AS reply JOIN room_fork_sources AS existing ON existing.message = reply.parent
    UNION
    SELECT reply.message, prior.source_topic, prior.source_id, prior.revision, prior.kind
    FROM protected_messages AS reply JOIN dependencies AS prior ON prior.message = reply.parent
)
INSERT OR IGNORE INTO room_fork_sources(message, source_topic, source_id, revision, kind)
SELECT message, source_topic, source_id, revision, kind FROM dependencies;
"""
