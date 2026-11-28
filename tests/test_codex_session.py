"""Local Codex title discovery reads only the current thread's metadata."""

import json

import pytest

from macp.codex_session import SessionError, detect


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
