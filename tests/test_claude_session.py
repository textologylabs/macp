"""Claude Code observations stay within one verified native transcript."""

import json
import os
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from macp import claude_session, session_ids
from macp.session_ids import HostBinding

IDENTITY = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def native(tmp_path, monkeypatch):
    home = tmp_path / "native-home"
    launch = tmp_path / "launch directory"
    launch.mkdir()
    locator = re.sub(r"[^a-zA-Z0-9]", "-", str(launch.resolve()))
    scope = home / "projects" / locator
    scope.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", IDENTITY)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(launch))
    return launch, scope, scope / f"{IDENTITY}.jsonl"


def custom_title(value, identity=IDENTITY):
    return json.dumps({"type": "custom-title", "sessionId": identity, "customTitle": value}) + "\n"


def test_reads_only_exact_transcript_and_latest_valid_title(native, monkeypatch):
    launch, scope, transcript = native
    sibling = scope.parent / "different-project"
    sibling.mkdir()
    (sibling / transcript.name).write_text(custom_title("Sibling project decoy"))
    (scope / f"{OTHER}.jsonl").write_text(custom_title("Sibling transcript decoy", OTHER))
    transcript.write_text(
        custom_title("Earlier")
        + json.dumps({"type": "assistant", "message": "Unchecked inline contents"})
        + "\n"
        + custom_title("Another session in this file", OTHER)
        + custom_title("Latest Exact Title")
        + custom_title("Rejected\nControl")
        + custom_title("Unparseable recursive record")
        + '{"type":"custom-title","customTitle":"unfinished'
    )
    opened = []
    original_open = os.open
    original_loads = json.loads

    def tracked_open(path, *args, **options):
        filename = Path(path).name
        opened.append(filename)
        if filename.endswith(".jsonl") and filename != transcript.name:
            pytest.fail("Adapter opened a different transcript")
        if filename == sibling.name:
            pytest.fail("Adapter entered a sibling project")
        return original_open(path, *args, **options)

    def load_metadata(raw):
        assert b"Unchecked inline contents" not in raw
        if b"Unparseable recursive record" in raw:
            raise RecursionError("fixture decoder depth")
        return original_loads(raw)

    monkeypatch.setattr(claude_session.os, "open", tracked_open)
    monkeypatch.setattr(claude_session, "json", SimpleNamespace(loads=load_metadata))
    binding = claude_session.calling_binding()
    assert binding.project == scope.name and binding.host_id == IDENTITY
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", OTHER)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(launch.parent))
    title = claude_session.observe_title(binding)
    assert title is not None and title.title == "Latest Exact Title"
    assert opened.count(transcript.name) == 1


def test_exact_launch_path_fallback_keeps_identity_when_title_is_missing(native, monkeypatch):
    launch, scope, transcript = native
    transcript.write_text(json.dumps({"type": "assistant", "message": "No title available"}) + "\n")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    assert claude_session.calling_binding().project is None
    binding = claude_session.calling_binding(launch)
    assert binding.project == scope.name and binding.host_id == IDENTITY
    assert claude_session.observe_title(binding) is None
    transcript.unlink()
    assert claude_session.calling_binding(launch).project is None


def test_old_title_observation_does_not_advance_when_only_inline_contents_append(native):
    _, _, transcript = native
    transcript.write_text(custom_title("Original"))
    binding = claude_session.calling_binding()
    before = claude_session.observe_title(binding)
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "user", "message": "Irrelevant inline contents"}) + "\n")
    assert claude_session.observe_title(binding) == before
    with transcript.open("a") as stream:
        stream.write(custom_title("Native Rename"))
    after = claude_session.observe_title(binding)
    assert before is not None and after is not None
    assert after.title == "Native Rename" and after.order > before.order
    assert after.source == before.source
    assert after.newer_than(before) is (before.source is not None)


def test_replaced_transcript_cannot_advance_an_untimed_title(native):
    _, _, transcript = native
    transcript.write_text(custom_title("Old native title") + custom_title("Current native title"))
    binding = claude_session.calling_binding()
    current = claude_session.observe_title(binding)
    replacement = transcript.with_suffix(".fixture")
    replacement.write_text('{"type":"assistant"}\n' * 20 + custom_title("Old native title"))
    replacement.replace(transcript)

    older = claude_session.observe_title(binding)
    assert current is not None and current.title == "Current native title"
    assert older is not None and older.title == "Old native title" and older.order > current.order
    if current.source is not None and older.source is not None:
        assert older.source != current.source
    assert not older.newer_than(current)


def test_native_snapshot_is_bounded_and_keeps_exact_title_order(native, monkeypatch):
    _, _, transcript = native
    monkeypatch.setattr(session_ids, "_METADATA_LIMIT", 256)
    prefix = (
        custom_title("Before bounded window")
        + json.dumps({"type": "assistant", "message": "x" * 1024})
        + "\n"
    )
    transcript.write_text(prefix)
    binding = claude_session.calling_binding()
    assert claude_session.observe_title(binding) is None
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write(custom_title("Inside bounded window"))
    observation = claude_session.observe_title(binding)
    assert observation is not None
    assert observation.title == "Inside bounded window"
    assert observation.ordinal == len(prefix.encode())


@pytest.mark.parametrize("linked", ["file", "scope", "projects"])
def test_native_binding_never_follows_unsafe_transcript_links(native, linked):
    launch, scope, transcript = native
    transcript.write_text(custom_title("Must remain unread behind a link"))
    binding = claude_session.calling_binding()
    path = {"file": transcript, "scope": scope, "projects": scope.parent}[linked]
    moved = launch.parent / f"moved-{linked}"
    path.rename(moved)
    path.symlink_to(moved, target_is_directory=linked != "file")
    assert claude_session.calling_binding().project is None
    assert claude_session.observe_title(binding) is None


def test_native_transcript_identity_requires_a_canonical_uuid(native, monkeypatch):
    _, scope, _ = native
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "../another-transcript")
    with pytest.raises(claude_session.SessionError, match="session UUID"):
        claude_session.calling_binding()
    assert (
        claude_session.observe_title(
            HostBinding("claude", "claude-code", "not-a-uuid", scope.name, "a" * 64)
        )
        is None
    )


def test_ambient_claude_home_cannot_supply_a_known_bindings_title(native, monkeypatch):
    launch, scope, transcript = native
    transcript.write_text('{"type":"assistant"}\n')
    binding = claude_session.calling_binding()
    assert binding.scope is not None and claude_session.observe_title(binding) is None
    other = launch.parent / "different-native-home"
    lookalike = other / "projects" / scope.name / transcript.name
    lookalike.parent.mkdir(parents=True)
    lookalike.write_text(custom_title("Unverified local title"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    rebound = claude_session.calling_binding()
    assert rebound.address == binding.address and rebound.scope != binding.scope
    original_open = os.open

    def guarded_open(path, *args, **kwargs):
        if Path(path).name == transcript.name:
            pytest.fail("Adapter opened an unverified Claude transcript")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(claude_session.os, "open", guarded_open)
    assert claude_session.observe_title(binding) is None
    assert claude_session.observe_title(replace(binding, scope=None)) is None
