"""Exercise additive upgrades against populated SQLite workspaces."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from macpd.receipts import HOLD_SCHEMA
from macpd.rooms.schema import COORDINATION_SCHEMA
from macpd.store import workspace as workspace_store
from macpd.store.schema import BASE_SCHEMA
from macpd.store.workspace import IncompatibleStoreError, bootstrap_workspace, connect

CONNECTOR_TABLES = {
    "sessions",
    "deliveries",
    "delivery_items",
    "agent_operation_receipts",
    "delivery_facts",
    "turn_events",
    "permission_requests",
    "permission_rules",
    "capability_proofs",
    "connector_notices",
    "managed_handoffs",
    "managed_session_starts",
    "native_turn_events",
    "wake_marks",
    "wakes",
    "provider_programs",
}


def _table_names(db):
    return {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}


def _snapshot(db, tables):
    return {
        table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
        for table in tables
    }


def _old_store(home, version):
    home.mkdir(mode=0o700)
    path = home / "messages.db"
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(BASE_SCHEMA)
        if version >= 2:
            db.executescript(COORDINATION_SCHEMA)
        if version >= 3:
            db.executescript(HOLD_SCHEMA)
        db.executescript(
            """
            INSERT INTO endpoints(id, label, trust, attested_by, addressed_only)
                VALUES ('human', 'human', 'owner', '', 0), ('agent', 'agent', 'member', 'owner', 1);
            INSERT INTO conversations(id, kind, name, coordinator)
                VALUES ('room', 'room', 'Review', 'human');
            INSERT INTO membership VALUES ('room', 'human', 1, 1, 1, 1),
                                          ('room', 'agent', 1, 1, 1, 0);
            INSERT INTO topics(id, conversation) VALUES ('topic', 'room');
            INSERT INTO messages VALUES
                (1, 'msg', 'topic', 1, 'human', 'key', 'digest', '{"revision":1}', '{}', NULL);
            INSERT INTO obligations VALUES ('msg', 'agent', 1, 'pending');
            INSERT INTO inbox VALUES ('agent', 1, 'entry', 'msg', 1);
            """
        )
        if version >= 2:
            db.executescript(
                """
                INSERT INTO room_membership_epochs(room, endpoint, epoch, joined)
                    VALUES ('room', 'human', 1, 1), ('room', 'agent', 1, 1);
                INSERT INTO request_details(id, message, recipient, requester_epoch)
                    VALUES ('request', 'msg', 'agent', 1);
                INSERT INTO request_evidence(request, actor, kind, occurred)
                    VALUES ('request', 'human', 'requested', '2026-12-04T00:00:00Z');
                """
            )
        if version >= 3:
            db.execute(
                "INSERT INTO action_holds VALUES ('human', 'hold', 'msg', 1, "
                "'agent', 1, 1, 'seen', 'pending')"
            )
        db.execute(f"PRAGMA user_version={version}")
        db.commit()
        old_tables = _table_names(db)
        assert old_tables.isdisjoint(CONNECTOR_TABLES)
        return _snapshot(db, old_tables)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_populated_store_upgrades_in_place(tmp_path, version):
    home = tmp_path / "workspace"
    before = _old_store(home, version)
    for _ in range(2):
        with closing(connect(home)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 4
            after = _table_names(db)
            assert set(before) | CONNECTOR_TABLES <= after
            if version == 3:
                assert after - before.keys() == CONNECTOR_TABLES
            assert _snapshot(db, before) == before
            assert _snapshot(db, CONNECTOR_TABLES) == dict.fromkeys(CONNECTOR_TABLES, [])
            assert [
                tuple(row) for row in db.execute("SELECT message, recipient FROM request_details")
            ] == [("msg", "agent")]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("version", [1, 2, 3])
def test_failed_upgrade_rolls_back_and_can_retry(tmp_path, monkeypatch, version):
    home = tmp_path / "workspace"
    before = _old_store(home, version)
    open_db = sqlite3.connect

    def deny_late_schema_change(action, name, _arg, _db, _context):
        if action == sqlite3.SQLITE_CREATE_TABLE and name == "connector_notices":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def open_with_authorizer(*args, **kwargs):
        db = open_db(*args, **kwargs)
        db.set_authorizer(deny_late_schema_change)
        return db

    with monkeypatch.context() as fault:
        fault.setattr(workspace_store.sqlite3, "connect", open_with_authorizer)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            connect(home)
    with closing(open_db(home / "messages.db")) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (version,)
        assert _table_names(db) == set(before)
        assert _snapshot(db, before) == before
    with closing(connect(home)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert CONNECTOR_TABLES <= _table_names(db)
        assert _snapshot(db, before) == before


def test_concurrent_openers_serialize_upgrade(tmp_path, monkeypatch):
    home = tmp_path / "workspace"
    before = _old_store(home, 1)
    upgrade = workspace_store._upgrade
    both_openers = Barrier(2, timeout=5)

    def overlapping_upgrade(db):
        both_openers.wait()
        upgrade(db)

    monkeypatch.setattr(workspace_store, "_upgrade", overlapping_upgrade)

    def open_store():
        with closing(connect(home)) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(lambda _: open_store(), range(2))) == [4, 4]
    with closing(connect(home)) as db:
        assert _snapshot(db, before) == before
        assert db.execute("SELECT count(*) FROM request_details").fetchone()[0] == 1


def test_new_and_future_store_versions(tmp_path):
    home = tmp_path / "workspace"
    workspace = bootstrap_workspace(home)
    assert bootstrap_workspace(home) == workspace
    with closing(connect(home)) as db:
        assert CONNECTOR_TABLES <= _table_names(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        db.execute("PRAGMA user_version=5")

    with pytest.raises(IncompatibleStoreError):
        connect(home)
    with closing(sqlite3.connect(home / "messages.db")) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (5,)


def test_delivery_facts_have_distinct_delivery_and_item_ordinals(tmp_path):
    workspace = bootstrap_workspace(tmp_path / "workspace")
    at = "2026-12-04T00:00:00Z"

    with closing(connect(workspace.path)) as db:
        db.execute(
            """INSERT INTO sessions(
               id, connector, adapter, kind, endpoint, conversation, name, folder, profile,
               permissions, state, state_at, created, owner
            ) VALUES ('session', 'connector', 'adapter', 'managed', ?, ?, 'Test', '.', 'neutral',
                      'ask', 'ready', ?, ?, ?)""",
            (
                workspace.agents[0].endpoint_id,
                workspace.room_id,
                at,
                at,
                workspace.human.endpoint_id,
            ),
        )
        db.execute(
            """INSERT INTO deliveries(id, session, kind, state, created, expires)
               VALUES ('delivery', 'session', 'request', 'pending', ?, ?)""",
            (at, at),
        )
        fact = """INSERT INTO delivery_facts(delivery, ordinal, fact, at, attester)
                  VALUES ('delivery', ?, 'queued', ?, 'manager')"""
        db.execute("INSERT INTO delivery_items(delivery, ordinal) VALUES ('delivery', 1)")
        db.execute(fact, (0, at))
        db.execute(fact, (1, at))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(fact, (0, at))
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.execute(fact, (None, at))
        assert tuple(
            db.execute("SELECT usage, usage_source, usage_scope FROM deliveries").fetchone()
        ) == (
            None,
            None,
            None,
        )


@pytest.mark.parametrize(
    "missing",
    [
        ("managed_session_starts",),
        ("native_turn_events", "managed_handoffs", "managed_session_starts"),
        ("wakes", "wake_marks"),
        ("provider_programs",),
    ],
)
def test_existing_version_four_installs_managed_runtime_once(tmp_path, missing):
    home = tmp_path / "workspace"
    bootstrap_workspace(home)
    added = set(missing)
    with closing(connect(home)) as db:
        for table in missing:
            db.execute(f'DROP TABLE "{table}"')
        original = _snapshot(db, _table_names(db))
    for _ in range(2):
        with closing(connect(home)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 4
            assert _table_names(db) == original.keys() | added
            assert _snapshot(db, original) == original
            assert _snapshot(db, added) == dict.fromkeys(added, [])
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
