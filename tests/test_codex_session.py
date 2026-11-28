"""Local Codex title discovery reads only the current thread's metadata."""

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from macp import codex_session
from macp.codex_session import SessionError, calling_binding, detect, observe_title


def test_detect_prefers_latest_exact_thread_title_and_observes_rename(tmp_path, monkeypatch):
    index = tmp_path / "session_index.jsonl"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-local")
    monkeypatch.setenv("CODEX_SESSION_ID", "different-storage-id")
    records = [
        {
            "id": "other-thread",
            "thread_name": "Other session",
            "updated_at": "2030-02-11T09:00:00Z",
        },
        {
            "id": "thread-local",
            "thread_name": "Current title",
            "updated_at": "2030-02-10T09:00:00.003456789Z",
        },
        {
            "id": "thread-local",
            "thread_name": "Older title",
            "updated_at": "2030-02-10T09:00:00.001Z",
        },
    ]
    index.write_text("".join(json.dumps(record) + "\n" for record in records))
    assert detect() == ("Current title", "thread-local")
    with index.open("a") as entries:
        entries.write(
            json.dumps(
                {
                    "id": "thread-local",
                    "thread_name": "Renamed session",
                    "updated_at": "2030-02-10T09:00:00.003456789Z",
                }
            )
            + "\n"
        )
        entries.write('{"incomplete":')
    assert detect() == ("Renamed session", "thread-local")


def test_detect_falls_back_to_session_id_and_explicit_title(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CODEX_SESSION_ID", "session-opaque")
    with pytest.raises(SessionError, match="pass --title"):
        detect()
    assert detect("Explicit title") == ("Explicit title", "session-opaque")
    with pytest.raises(SessionError, match="single line"):
        detect("Injected\nTitle")


def test_detect_requires_the_calling_thread_identity(monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    with pytest.raises(SessionError, match="thread ID"):
        detect("Explicit title")
    monkeypatch.setenv("CODEX_THREAD_ID", "an\ninvalid-id")
    with pytest.raises(SessionError, match="thread ID"):
        detect()


def test_detect_prefers_a_valid_timestamp_to_an_untimed_rename(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-local")
    records = [
        {"thread_name": "Blank", "updated_at": None},
        {"thread_name": "Last timed title", "updated_at": "2030-03-01T00:00:00+00:00"},
        {"thread_name": "Invalid date", "updated_at": "2030-02-30T10:00:00Z"},
        {"thread_name": "No timezone", "updated_at": "2030-03-04T10:00:00"},
        {"thread_name": " ", "updated_at": "2030-03-05T10:00:00Z"},
        {"thread_name": 123, "updated_at": "2030-03-06T10:00:00Z"},
    ]
    index = tmp_path / "session_index.jsonl"
    index.write_text(
        "".join(json.dumps({"id": "thread-local", **record}) + "\n" for record in records)
    )
    assert detect() == ("Last timed title", "thread-local")


def test_detect_allows_an_explicit_title_when_the_index_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-local")
    (tmp_path / "session_index.jsonl").write_bytes(b"\xff")
    with pytest.raises(SessionError, match="pass --title"):
        detect()
    assert detect("Current title") == ("Current title", "thread-local")


def test_known_idle_binding_observes_exact_title_with_nanosecond_order(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "calling-thread")
    known = replace(calling_binding(), host_id="idle-thread")
    index = tmp_path / "session_index.jsonl"
    rows = [
        {
            "id": known.host_id,
            "thread_name": "Native Exact",
            "updated_at": "2030-02-10T09:00:00.000000009Z",
        },
        {
            "id": known.host_id,
            "thread_name": "Older",
            "updated_at": "2030-02-10T09:00:00.000000008Z",
        },
        {"id": "calling-thread", "thread_name": "Unrelated", "updated_at": "2031-01-01T00:00:00Z"},
        {"id": known.host_id, "thread_name": "Unsafe\nTitle", "updated_at": "2032-01-01T00:00:00Z"},
    ]
    index.write_text("".join(json.dumps(row) + "\n" for row in rows))
    observation = observe_title(known)
    assert observation is not None and observation.title == "Native Exact"
    assert observation.updated_ns % 1_000_000_000 == 9
    current = observe_title(calling_binding())
    assert current is not None and current.title == "Unrelated"


def test_calling_binding_retains_verified_fallback_even_with_no_title(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CODEX_SESSION_ID", "known-thread-without-title")
    binding = calling_binding()
    assert (binding.agent, binding.provider, binding.host_id) == (
        "codex",
        "codex",
        "known-thread-without-title",
    )
    assert observe_title(binding) is None


def test_known_binding_does_not_follow_a_linked_index(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "native-thread")
    target = tmp_path / "linked-index"
    target.write_text(
        json.dumps({"id": "native-thread", "thread_name": "Outside configured index"})
    )
    (tmp_path / "session_index.jsonl").symlink_to(target)
    assert observe_title(calling_binding()) is None


def test_native_decoder_depth_failure_does_not_override_last_valid_title(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "native-thread")
    record = json.dumps({"id": "native-thread", "thread_name": "Known title"})
    (tmp_path / "session_index.jsonl").write_text(record + "\nunparseable-depth-fixture\n")
    original = json.loads

    def load(value):
        if value in {"unparseable-depth-fixture\n", b"unparseable-depth-fixture\n"}:
            raise RecursionError("fixture decoder depth")
        return original(value)

    monkeypatch.setattr(codex_session, "json", SimpleNamespace(loads=load))
    assert detect() == ("Known title", "native-thread")
    title = observe_title(calling_binding())
    assert title is not None and title.title == "Known title"


def test_ambient_codex_home_cannot_supply_a_known_bindings_title(tmp_path, monkeypatch):
    original = tmp_path / "verified"
    other = tmp_path / "other"
    original.mkdir()
    other.mkdir()
    monkeypatch.setenv("CODEX_THREAD_ID", "native-thread")
    monkeypatch.setenv("CODEX_HOME", str(original))
    binding = calling_binding()
    assert binding.scope is not None and observe_title(binding) is None
    (other / "session_index.jsonl").write_text(
        json.dumps({"id": "native-thread", "thread_name": "Unverified local title"}) + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(other))
    lookalike = calling_binding()
    assert lookalike.address == binding.address and lookalike.scope != binding.scope
    original_open = os.open

    def guarded_open(path, *args, **kwargs):
        if Path(path).name == "session_index.jsonl":
            pytest.fail("Adapter opened an unverified Codex index")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(codex_session.os, "open", guarded_open)
    assert observe_title(binding) is None
    assert observe_title(replace(binding, scope=None)) is None
