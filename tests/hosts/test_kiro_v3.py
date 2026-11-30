import json
import sqlite3
from pathlib import Path
from runpy import run_path

import pytest

from macpd.adapters import HostIdentity, ManagedBrief, SteeringManager, discover

PACKAGE = Path(__file__).resolve().parents[2] / "adapters" / "kiro"


def test_kiro_detection_and_read_only_steering_repair_then_remove(tmp_path):
    candidate = tmp_path / "bin" / "kiro-cli"
    evidence = {"macp.kiro": (candidate,)}
    result, = discover((PACKAGE,), evidence)
    assert result.state == "available"
    candidate.parent.mkdir()
    candidate.touch()
    result, = discover((PACKAGE,), evidence)
    assert result.state == "detected"
    assert result.manifest.host_kind == "kiro"
    assert result.manifest.capabilities == {"register", "collect", "receipt", "reply"}
    adapter = run_path(str(PACKAGE / result.manifest.entrypoint))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    identity = HostIdentity("kiro", "fixture-installation", "fixture-session")
    manager = SteeringManager(workspace, lambda _: True, lambda _: None)
    preview = adapter["preview_steering"]
    brief = ManagedBrief("r1", "Collect only requests addressed to this session.")
    draft = preview(manager, identity, brief)
    assert draft.path == workspace / ".kiro" / "steering" / "agent-crowd.md"
    manager.apply(draft)
    installed = draft.path.read_bytes()
    draft.path.chmod(0o400)
    with pytest.raises(PermissionError, match="read-only"):
        manager.apply(preview(manager, identity, None, previous=brief))
    assert draft.path.read_bytes() == installed
    draft.path.chmod(0o600)
    manager.apply(preview(manager, identity, None, previous=brief))
    assert not draft.path.exists()


_SESSION = "84f9549d-1cd8-4e0f-80cd-695fb4ef200f"
_OTHER = "e1fd36e4-9282-49e7-806f-987fa1913aef"
_PROMPT = "Approved pairing challenge: crowd-2f08c1"
_MARKER = "crowd-2f08c1"


def _kiro_turn(prompt, reply, *, message_id="provider-message"):
    return {
        "user": {"content": {"Prompt": {"prompt": prompt}}},
        "assistant": {"Response": {"content": reply, "message_id": message_id}},
    }


def _write_kiro_turns(db_path, workspace, session_id, turns, *, embedded_id=None):
    value = {"conversation_id": embedded_id or session_id, "history": turns}
    with sqlite3.connect(db_path) as db:
        db.execute(
            """INSERT OR REPLACE INTO conversations_v2
               (key, conversation_id, value, created_at, updated_at)
               VALUES (?, ?, ?, 10, 20)""",
            (str(workspace), session_id, json.dumps(value)),
        )


@pytest.fixture
def kiro_store(tmp_path):
    home = tmp_path.resolve()
    path = home / "Library" / "Application Support" / "kiro-cli" / "data.sqlite3"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE conversations_v2 (
                key TEXT NOT NULL, conversation_id TEXT NOT NULL, value TEXT NOT NULL,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                PRIMARY KEY (key, conversation_id)
            )"""
        )
        db.execute("CREATE TABLE auth_kv (key TEXT PRIMARY KEY, value TEXT)")
    path.chmod(0o600)
    return home, path


def test_kiro_discovery_and_exact_reply_across_fresh_reads(kiro_store):
    from macpd.adapters import native_sessions

    home, db = kiro_store
    selected, other = home / "selected", home / "other"
    old_turn = _kiro_turn(_PROMPT, _MARKER)
    _write_kiro_turns(db, selected, _SESSION, [old_turn])
    _write_kiro_turns(db, other, _OTHER, [old_turn])
    candidates, unavailable = native_sessions.discover(home)
    assert "kiro" not in {item["host"] for item in unavailable}
    candidate = next(item for item in candidates if item.session_id == _SESSION)
    assert len(candidates) == 2
    assert candidate.workspace == str(selected)
    assert candidate.title == "Kiro conversation"

    offset = native_sessions.boundary(candidate)
    assert offset == 1
    assert native_sessions.response(candidate, offset, _PROMPT, _MARKER) is None
    _write_kiro_turns(db, other, _OTHER, [old_turn, old_turn])
    _write_kiro_turns(db, selected, _SESSION, [old_turn, _kiro_turn("unrelated", _MARKER)])
    assert native_sessions.response(candidate, offset, _PROMPT, _MARKER) is None
    _write_kiro_turns(db, selected, _SESSION, [old_turn, _kiro_turn(_PROMPT, _MARKER + "\nReady.")])
    assert native_sessions.response(candidate, offset, _PROMPT, _MARKER) == _MARKER + "\nReady."


@pytest.mark.parametrize(
    "new_turns",
    [
        [_kiro_turn(_PROMPT, _MARKER, message_id=None)],
        [_kiro_turn(_PROMPT, _MARKER + "-incorrect")],
        [_kiro_turn(_PROMPT, _MARKER), _kiro_turn(_PROMPT, _MARKER)],
        [{"user": {"content": {"Prompt": {"prompt": _PROMPT}}}, "assistant": {"ToolUse": {}}}],
    ],
)
def test_kiro_rejects_ambiguous_or_nonprovider_answers(kiro_store, new_turns):
    from macpd.adapters import kiro_host

    home, db = kiro_store
    workspace = home / "selected"
    _write_kiro_turns(db, workspace, _SESSION, [])
    candidate, = kiro_host.discover(home)
    offset = kiro_host.boundary(candidate)
    _write_kiro_turns(db, workspace, _SESSION, new_turns)
    assert kiro_host.response(candidate, offset, _PROMPT, _MARKER) is None


def test_kiro_rejects_mismatched_duplicate_and_replaced_store(kiro_store):
    from macpd.adapters import kiro_host

    home, db = kiro_store
    selected = home / "selected"
    _write_kiro_turns(db, selected, _SESSION, [])
    candidate, = kiro_host.discover(home)
    _write_kiro_turns(db, home / "other", _SESSION, [])
    assert kiro_host.discover(home) == []
    _write_kiro_turns(db, selected, _SESSION, [], embedded_id=_OTHER)
    with pytest.raises(ValueError, match="attributed"):
        kiro_host.boundary(candidate)
    db.rename(db.with_suffix(".old"))
    db.touch(mode=0o600)
    with pytest.raises(PermissionError, match="replaced"):
        kiro_host.boundary(candidate)
