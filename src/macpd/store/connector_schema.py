"""Additive schema for session, delivery and permission records."""

MANAGED_RUNTIME_SCHEMA = """
CREATE TABLE IF NOT EXISTS managed_session_starts (
    owner TEXT NOT NULL REFERENCES endpoints(id),
    key TEXT NOT NULL,
    digest TEXT NOT NULL,
    session TEXT NOT NULL UNIQUE,
    endpoint TEXT NOT NULL UNIQUE REFERENCES endpoints(id),
    conversation TEXT NOT NULL UNIQUE REFERENCES conversations(id),
    PRIMARY KEY(owner, key)
);
CREATE TABLE IF NOT EXISTS managed_handoffs (
    delivery TEXT NOT NULL PRIMARY KEY REFERENCES deliveries(id),
    handed_at TEXT NOT NULL,
    stop_reason TEXT,
    stop_at TEXT,
    CHECK((stop_reason IS NULL) = (stop_at IS NULL))
);
CREATE TABLE IF NOT EXISTS native_turn_events (
    delivery TEXT NOT NULL REFERENCES managed_handoffs(delivery),
    seq INTEGER NOT NULL CHECK(seq > 0),
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 0 CHECK(applied IN (0, 1)),
    PRIMARY KEY(delivery, seq)
);
CREATE TABLE IF NOT EXISTS wake_marks (
    endpoint TEXT NOT NULL PRIMARY KEY REFERENCES endpoints(id),
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wakes (
    endpoint TEXT NOT NULL REFERENCES endpoints(id),
    message TEXT NOT NULL REFERENCES messages(id),
    position INTEGER NOT NULL,
    conversation TEXT NOT NULL REFERENCES conversations(id),
    state TEXT NOT NULL CHECK(state IN (
        'pending', 'sending', 'woken', 'awake', 'unreachable', 'absent', 'failed', 'unknown'
    )),
    recorded TEXT NOT NULL,
    settled TEXT,
    PRIMARY KEY(endpoint, message)
);
CREATE INDEX IF NOT EXISTS wakes_by_state ON wakes(state, endpoint, position);
CREATE TABLE IF NOT EXISTS provider_programs (
    provider TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    identity TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('detected', 'installed')),
    recorded TEXT NOT NULL,
    PRIMARY KEY(provider, name)
);
"""
# Mail already in an endpoint's inbox when it becomes eligible for wakes is not new mail:
# move the endpoint's wake mark up to its inbox high-water mark.
WAKE_MARK_RAISE = """
INSERT INTO wake_marks(endpoint, position)
SELECT ?, COALESCE(MAX(position), 0) FROM inbox WHERE endpoint = ?
ON CONFLICT(endpoint) DO UPDATE SET position = MAX(position, excluded.position)
"""
# Tables a current-version store gains on open if it lacks them.
MANAGED_RUNTIME_TABLES = (
    "managed_session_starts",
    "managed_handoffs",
    "native_turn_events",
    "wake_marks",
    "wakes",
    "provider_programs",
)

CONNECTOR_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT NOT NULL PRIMARY KEY,
    connector TEXT NOT NULL,
    adapter TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('managed', 'attached')),
    endpoint TEXT NOT NULL UNIQUE REFERENCES endpoints(id),
    conversation TEXT NOT NULL REFERENCES conversations(id),
    native_id TEXT,
    name TEXT NOT NULL,
    folder TEXT NOT NULL,
    extra_folders TEXT NOT NULL DEFAULT '[]',
    model_requested TEXT,
    model_reported TEXT,
    profile TEXT NOT NULL,
    permissions TEXT NOT NULL,
    brief TEXT,
    state TEXT NOT NULL,
    reason TEXT,
    detail TEXT,
    state_at TEXT NOT NULL,
    last_active_at TEXT,
    tool_version TEXT,
    driver_version TEXT,
    declared_capabilities TEXT NOT NULL DEFAULT '{}',
    usage TEXT,
    created TEXT NOT NULL,
    owner TEXT NOT NULL REFERENCES endpoints(id),
    active_delivery TEXT,
    check_passed INTEGER NOT NULL DEFAULT 0 CHECK(check_passed IN (0, 1)),
    consent_granted INTEGER NOT NULL DEFAULT 0 CHECK(consent_granted IN (0, 1)),
    listening INTEGER NOT NULL DEFAULT 0 CHECK(listening IN (0, 1)),
    FOREIGN KEY(id, active_delivery) REFERENCES deliveries(session, id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT NOT NULL PRIMARY KEY,
    session TEXT NOT NULL REFERENCES sessions(id),
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    held_reason TEXT,
    route_ref TEXT,
    created TEXT NOT NULL,
    expires TEXT NOT NULL,
    outcome_message TEXT REFERENCES messages(id),
    failure TEXT,
    attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt > 0),
    started TEXT,
    usage TEXT,
    usage_source TEXT,
    usage_scope TEXT,
    retry_of TEXT UNIQUE REFERENCES deliveries(id),
    slot_released INTEGER NOT NULL DEFAULT 0 CHECK(slot_released IN (0, 1)),
    allowed_ops TEXT NOT NULL DEFAULT '[]',
    UNIQUE(session, id)
);
CREATE TABLE IF NOT EXISTS agent_operation_receipts (
    delivery TEXT NOT NULL REFERENCES deliveries(id),
    operation TEXT NOT NULL CHECK(operation IN ('answer', 'start_guide')),
    input_digest TEXT NOT NULL,
    result TEXT NOT NULL,
    guide TEXT,
    committed TEXT NOT NULL,
    PRIMARY KEY(delivery, operation)
);
CREATE TABLE IF NOT EXISTS delivery_items (
    delivery TEXT NOT NULL REFERENCES deliveries(id),
    ordinal INTEGER NOT NULL CHECK(ordinal > 0),
    request TEXT,
    message TEXT REFERENCES messages(id),
    pairing TEXT,
    hold_owner TEXT,
    hold_action TEXT,
    message_revision INTEGER,
    recipient_epoch INTEGER,
    PRIMARY KEY(delivery, ordinal)
);
CREATE TABLE IF NOT EXISTS delivery_facts (
    delivery TEXT NOT NULL REFERENCES deliveries(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    fact TEXT NOT NULL,
    at TEXT NOT NULL,
    attester TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY(delivery, ordinal, fact)
);
CREATE TABLE IF NOT EXISTS turn_events (
    delivery TEXT NOT NULL REFERENCES deliveries(id),
    seq INTEGER NOT NULL CHECK(seq > 0),
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(delivery, seq)
);
CREATE TABLE IF NOT EXISTS permission_requests (
    id TEXT NOT NULL PRIMARY KEY,
    session TEXT NOT NULL,
    delivery TEXT NOT NULL,
    tool_call TEXT NOT NULL,
    tool TEXT NOT NULL,
    input TEXT NOT NULL,
    summary TEXT NOT NULL,
    state TEXT NOT NULL,
    created TEXT NOT NULL,
    expires TEXT NOT NULL,
    decided_by TEXT REFERENCES endpoints(id),
    decided_at TEXT,
    rule TEXT,
    message TEXT,
    suggested_rule TEXT,
    UNIQUE(session, delivery, tool_call),
    FOREIGN KEY(session, delivery) REFERENCES deliveries(session, id)
);
CREATE TABLE IF NOT EXISTS permission_rules (
    id TEXT NOT NULL PRIMARY KEY,
    session TEXT NOT NULL REFERENCES sessions(id),
    tool TEXT NOT NULL,
    match TEXT NOT NULL,
    created TEXT NOT NULL,
    from_request TEXT REFERENCES permission_requests(id)
);
CREATE TABLE IF NOT EXISTS capability_proofs (
    connector TEXT NOT NULL,
    adapter TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    driver_version TEXT NOT NULL,
    capability TEXT NOT NULL,
    result TEXT NOT NULL CHECK(result IN ('proven', 'failed')),
    source TEXT NOT NULL,
    at TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY(connector, adapter, tool_version, driver_version, capability)
);
CREATE TABLE IF NOT EXISTS connector_notices (
    connector TEXT NOT NULL,
    owner TEXT NOT NULL REFERENCES endpoints(id),
    acknowledged TEXT NOT NULL,
    PRIMARY KEY(connector, owner)
);
CREATE INDEX IF NOT EXISTS deliveries_by_session ON deliveries(session, created, id);
CREATE INDEX IF NOT EXISTS delivery_items_by_message ON delivery_items(message);
CREATE INDEX IF NOT EXISTS permission_requests_by_delivery ON permission_requests(delivery);
CREATE INDEX IF NOT EXISTS permission_rules_by_session ON permission_rules(session);
"""
    + MANAGED_RUNTIME_SCHEMA
)
