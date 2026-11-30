"""Exact identity and same-turn collection using anonymized native record shapes."""

import hashlib
import json
from uuid import uuid4

import pytest

from macpd.adapters.native_sessions import boundary, discover, response, response_by_digest


def append(path, *rows):
    with path.open("a", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row) + "\n")


def codex(path, ident):
    path.parent.mkdir(parents=True, exist_ok=True)
    append(
        path,
        {
            "type": "session_meta",
            "payload": {"id": ident, "session_id": ident, "cwd": "/Example", "cli_version": "1.0"},
        },
    )


def codex_message(role, text, phase=None):
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "phase": phase,
            "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        },
    }


def test_codex_same_title_and_prior_reply_do_not_pair(tmp_path):
    home = tmp_path.resolve()
    folder = home / ".codex/sessions/2026/11/30"
    one, two = str(uuid4()), str(uuid4())
    first, sibling = (folder / f"rollout-2026-11-30T10-00-00-{ident}.jsonl" for ident in (one, two))
    codex(first, one)
    codex(sibling, two)
    append(
        home / ".codex/session_index.jsonl",
        *({"id": ident, "thread_name": "Same title"} for ident in (one, two)),
    )
    user = codex_message("user", "exact prompt")
    answer = codex_message("assistant", "exact marker", "final_answer")
    append(first, user, answer)
    candidates, unavailable = discover(home)
    assert [item.title for item in candidates] == ["Same title", "Same title"]
    assert {item["host"] for item in unavailable} == {"claude", "kiro"}
    selected = next(item for item in candidates if item.session_id == one)
    offset = boundary(selected)
    append(sibling, user, answer)
    assert response(selected, offset, "exact prompt", "exact marker") is None
    append(
        first,
        user,
        {"type": "event_msg", "payload": {"message": "exact marker"}},
        codex_message("user", "different prompt"),
        answer,
    )
    assert response(selected, offset, "exact prompt", "exact marker") is None
    append(first, user, answer)
    assert response(selected, offset, "exact prompt", "exact marker") == "exact marker"
    first.rename(first.with_suffix(".original"))
    first.symlink_to(sibling)
    with pytest.raises(OSError):
        response(selected, offset, "exact prompt", "exact marker")


def claude_event(ident, role, text, *, parent=None, sidechain=False, synthetic=False):
    native_message = {"role": role, "content": [{"type": "text", "text": text}]}
    if role == "assistant":
        native_message.update(
            model="<synthetic>" if synthetic else "claude-example", stop_reason="end_turn"
        )
    return {
        "type": role,
        "sessionId": ident,
        "uuid": str(uuid4()),
        "parentUuid": parent,
        "isSidechain": sidechain,
        "cwd": "/Example",
        "version": "1.0",
        "message": native_message,
    }


def test_claude_ignores_sibling_sidechain_synthetic_and_unrelated_parent(tmp_path):
    home = tmp_path.resolve()
    folder = home / ".claude/projects/example"
    folder.mkdir(parents=True)
    ident, sibling = str(uuid4()), str(uuid4())
    path = folder / f"{ident}.jsonl"
    append(
        path,
        claude_event(ident, "user", "previous message"),
        {"type": "custom-title", "sessionId": ident, "customTitle": "Exact chat"},
    )
    candidates, _ = discover(home)
    (selected,) = candidates
    assert selected.title == "Exact chat"
    offset = boundary(selected)
    user = claude_event(ident, "user", "prompt")
    parent = user["uuid"]
    append(
        path,
        user,
        claude_event(sibling, "assistant", "marker\nreply", parent=parent),
        claude_event(ident, "assistant", "marker\nreply", parent=str(uuid4())),
        claude_event(ident, "assistant", "marker\nreply", parent=parent, sidechain=True),
        claude_event(ident, "assistant", "marker\nreply", parent=parent, synthetic=True),
    )
    assert response(selected, offset, "prompt", "marker") is None
    attachment = {
        "type": "attachment",
        "sessionId": ident,
        "uuid": str(uuid4()),
        "parentUuid": parent,
        "isSidechain": False,
    }
    append(
        path,
        attachment,
        claude_event(ident, "assistant", "marker\nreply", parent=attachment["uuid"]),
    )
    assert response(selected, offset, "prompt", "marker") == "marker\nreply"
    exact = hashlib.sha256(b"prompt").hexdigest()
    near = hashlib.sha256(b"prompt\n").hexdigest()
    assert response_by_digest(selected, offset, exact, "marker") == "marker\nreply"
    assert response_by_digest(selected, offset, near, "marker") is None
