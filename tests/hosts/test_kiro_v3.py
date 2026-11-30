import hashlib
import json
from pathlib import Path
from runpy import run_path
from uuid import NAMESPACE_OID, uuid5

import pytest

from macpd.adapters import HostIdentity, ManagedBrief, SteeringManager, discover

PACKAGE = Path(__file__).resolve().parents[2] / "adapters" / "kiro"


def test_kiro_detection_and_read_only_steering_repair_then_remove(tmp_path):
    candidate = tmp_path / "bin" / "kiro-cli"
    evidence = {"macp.kiro": (candidate,)}
    (result,) = discover((PACKAGE,), evidence)
    assert result.state == "available"
    candidate.parent.mkdir()
    candidate.touch()
    (result,) = discover((PACKAGE,), evidence)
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


def _kiro_turn(index, prompt, answer, *, success=True, provider=True):
    user_id = str(uuid5(NAMESPACE_OID, f"prompt-{index}"))
    answer_id = str(uuid5(NAMESPACE_OID, f"reply-{index}"))
    rows = [
        {
            "version": "v1",
            "kind": kind,
            "data": {"message_id": ident, "content": [{"kind": "text", "data": text}]},
        }
        for kind, ident, text in (
            ("Prompt", user_id, prompt),
            ("AssistantMessage" if provider else "ToolResult", answer_id, answer),
        )
    ]
    meta = {
        "end_reason": "UserTurnEnd" if success else "Interrupted",
        "result": {"Ok": None} if success else {"Err": None},
        "message_ids": [user_id, answer_id],
    }
    return rows, meta


@pytest.fixture
def kiro_store(tmp_path, monkeypatch):
    monkeypatch.delenv("KIRO_HOME", raising=False)
    home = tmp_path.resolve()
    store = home / ".kiro" / "sessions" / "cli"
    store.mkdir(parents=True)

    def write(workspace, session_id, turns, *, embedded_id=None):
        path = store / f"{session_id}.jsonl"
        rows = [row for turn, _ in turns for row in turn]
        path.write_text("".join(f"{json.dumps(row)}\n" for row in rows))
        path.chmod(0o600)
        meta = path.with_suffix(".json")
        meta.write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "cwd": str(workspace),
                    "session_state": {
                        "version": "v1",
                        "rts_model_state": {"conversation_id": embedded_id or session_id},
                        "conversation_metadata": {
                            "user_turn_metadatas": [header for _, header in turns],
                        },
                    },
                }
            )
        )
        meta.chmod(0o600)
        return path

    return home, write


def test_kiro_discovery_and_exact_reply_across_fresh_reads(kiro_store):
    from macpd.adapters import native_sessions

    home, write = kiro_store
    selected, other = home / "selected", home / "other"
    old_turn = _kiro_turn(0, _PROMPT, _MARKER)
    write(selected, _SESSION, [old_turn])
    write(other, _OTHER, [old_turn])
    candidates, unavailable = native_sessions.discover(home)
    assert "kiro" not in {item["host"] for item in unavailable}
    candidate = next(item for item in candidates if item.session_id == _SESSION)
    assert len(candidates) == 2
    assert candidate.workspace == str(selected)
    assert candidate.title == "Kiro conversation"

    offset = native_sessions.boundary(candidate)
    assert offset > 0
    assert native_sessions.response(candidate, offset, _PROMPT, _MARKER) is None
    write(other, _OTHER, [old_turn, _kiro_turn(1, _PROMPT, _MARKER)])
    write(selected, _SESSION, [old_turn, _kiro_turn(2, "unrelated", _MARKER)])
    assert native_sessions.response(candidate, offset, _PROMPT, _MARKER) is None
    write(selected, _SESSION, [old_turn, _kiro_turn(3, _PROMPT, _MARKER + "\nReady.")])
    assert native_sessions.response(candidate, offset, _PROMPT, _MARKER) == _MARKER + "\nReady."
    exact = hashlib.sha256(_PROMPT.encode()).hexdigest()
    near = hashlib.sha256((_PROMPT + "\n").encode()).hexdigest()
    assert (
        native_sessions.response_by_digest(candidate, offset, exact, _MARKER)
        == _MARKER + "\nReady."
    )
    assert native_sessions.response_by_digest(candidate, offset, near, _MARKER) is None


@pytest.mark.parametrize(
    "new_turns",
    [
        [_kiro_turn(1, _PROMPT, _MARKER, success=False)],
        [_kiro_turn(1, _PROMPT, _MARKER, provider=False)],
        [_kiro_turn(1, _PROMPT, _MARKER + "-incorrect")],
        [_kiro_turn(1, _PROMPT, _MARKER), _kiro_turn(2, _PROMPT, _MARKER)],
    ],
)
def test_kiro_rejects_ambiguous_or_nonprovider_answers(kiro_store, new_turns):
    from macpd.adapters import kiro_host

    home, write = kiro_store
    workspace = home / "selected"
    write(workspace, _SESSION, [])
    (candidate,) = kiro_host.discover(home)
    offset = kiro_host.boundary(candidate)
    write(workspace, _SESSION, new_turns)
    assert kiro_host.response(candidate, offset, _PROMPT, _MARKER) is None


def test_kiro_rejects_mismatched_metadata_and_replaced_store(kiro_store):
    from macpd.adapters import kiro_host

    home, write = kiro_store
    selected = home / "selected"
    path = write(selected, _SESSION, [])
    (candidate,) = kiro_host.discover(home)
    write(selected, _SESSION, [], embedded_id=_OTHER)
    assert kiro_host.discover(home) == []
    with pytest.raises(ValueError, match="attributed"):
        kiro_host.boundary(candidate)
    path.rename(path.with_suffix(".old"))
    write(selected, _SESSION, [])
    with pytest.raises(PermissionError, match="replaced"):
        kiro_host.boundary(candidate)


def test_kiro_home_override_must_be_absolute_private_and_canonical(kiro_store, monkeypatch):
    from macpd.adapters import kiro_host

    home, write = kiro_store
    write(home / "selected", _SESSION, [])
    config = home / ".kiro"
    config.chmod(0o700)
    monkeypatch.setenv("KIRO_HOME", str(config))
    (candidate,) = kiro_host.discover(home / "unused")
    assert candidate.session_id == _SESSION
    config.chmod(0o755)
    assert kiro_host.discover(home) == []
    config.chmod(0o700)
    alias = home / "alias"
    alias.symlink_to(config, target_is_directory=True)
    monkeypatch.setenv("KIRO_HOME", str(alias))
    assert kiro_host.discover(home) == []
    monkeypatch.setenv("KIRO_HOME", ".kiro")
    assert kiro_host.discover(home) == []


def test_kiro_stream_attests_only_exact_plain_text_completion():
    from macpd.adapters.kiro_host import stream_response

    events = [
        {"type": "runStarted", "data": {"engine": "v2", "payloadSchema": "acp"}},
        {
            "type": "sessionUpdate",
            "data": {
                "sessionId": _SESSION,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": _MARKER},
                },
            },
        },
        {
            "type": "runFinished",
            "data": {
                "sessionId": _SESSION,
                "status": "success",
                "stopReason": "end_turn",
                "finalTextTruncated": False,
                "finalText": _MARKER,
            },
        },
    ]

    def encode():
        return "\n".join(map(json.dumps, events)).encode()

    assert stream_response(encode(), _SESSION) == _MARKER
    assert stream_response(encode(), _OTHER) is None
    events[-1]["data"]["finalTextTruncated"] = True
    assert stream_response(encode(), _SESSION) is None
    events[-1]["data"]["finalTextTruncated"] = False
    events[1]["data"]["update"]["content"]["text"] = "mismatch"
    assert stream_response(encode(), _SESSION) is None
