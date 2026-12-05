"""Interactive Kiro callers cannot bind a route using unverified identity data."""

import io
import json
import sys
from pathlib import Path

import pytest

from macp import kiro_session


@pytest.mark.parametrize(
    "stdin",
    [
        "",
        json.dumps(
            {
                "hook_event_name": "SessionStart",
                "cwd": "/synthetic/workspace",
                "session_id": "3d39cee5-b34f-43a6-8d34-d73dc6eb2298",
            }
        ),
    ],
)
def test_calling_binding_requires_verified_per_chat_identity(monkeypatch, stdin):
    root_id = "de8673f4-de77-493b-ab23-95e07391814b"
    monkeypatch.setenv("KIRO_SESSION_ID", root_id)
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

    with pytest.raises(kiro_session.SessionError, match="verifiable per-chat ID") as error:
        kiro_session.calling_binding()

    assert root_id not in str(error.value)


@pytest.mark.parametrize("event", ["SessionStart", "AgentSpawn", "agentSpawn"])
def test_session_start_uses_native_chat_uuid(monkeypatch, event):
    root_id = "de8673f4-de77-493b-ab23-95e07391814b"
    fork_id = "3d39cee5-b34f-43a6-8d34-d73dc6eb2298"
    monkeypatch.setenv("KIRO_SESSION_ID", root_id)
    monkeypatch.setattr(kiro_session, "_cli_ancestor", lambda: True)
    source = io.BytesIO(json.dumps({"hook_event_name": event, "session_id": fork_id}).encode())

    binding = kiro_session.calling_binding(session_start=source)

    assert (binding.agent, binding.provider, binding.host_id) == ("kiro", "kiro", fork_id)


def test_session_start_requires_terminal_cli_context(monkeypatch):
    monkeypatch.setattr(kiro_session, "_cli_ancestor", lambda: False)
    source = io.BytesIO(
        b'{"hook_event_name":"SessionStart","session_id":"3d39cee5-b34f-43a6-8d34-d73dc6eb2298"}'
    )

    with pytest.raises(kiro_session.SessionError, match="local terminal CLI"):
        kiro_session.calling_binding(session_start=source)
    assert source.tell() == 0


@pytest.mark.parametrize(
    "payload",
    [
        b"x",
        b" " * (16 * 1024 + 1),
        b'["SessionStart"]',
        b'{"hook_event_name":[]}',
        b'{"hook_event_name":"Stop","session_id":"3d39cee5-b34f-43a6-8d34-d73dc6eb2298"}',
        b'{"hook_event_name":"SessionStart","session_id":"1234"}',
        b'{"hook_event_name":"SessionStart","session_id":"3D39CEE5-B34F-43A6-8D34-D73DC6EB2298"}',
    ],
)
def test_session_start_refuses_invalid_payload(monkeypatch, payload):
    monkeypatch.setattr(kiro_session, "_cli_ancestor", lambda: True)

    with pytest.raises(kiro_session.SessionError):
        kiro_session.calling_binding(session_start=io.BytesIO(payload))


def test_cli_ancestry_checks_native_executable_and_same_user(monkeypatch):
    executable = Path("/synthetic/bin/kiro-cli")
    monkeypatch.setattr(kiro_session.os, "getppid", lambda: 12)
    monkeypatch.setattr(kiro_session.os, "geteuid", lambda: 501)
    parents = {
        12: (11, 501, Path("/bin/sh")),
        11: (10, 501, Path("/synthetic/bin/kiro")),
        10: (1, 501, executable),
    }
    monkeypatch.setattr(kiro_session, "_parent_process", parents.__getitem__)

    assert kiro_session._cli_ancestor() == executable

    parents[11] = (10, 502, Path("/synthetic/bin/kiro"))
    assert kiro_session._cli_ancestor() is None

    parents[11] = (1, 501, Path("/synthetic/bin/kiro"))
    assert kiro_session._cli_ancestor() is None


@pytest.mark.parametrize("prefix", ["", "sess_"])
def test_explicit_id_uses_exact_local_cli_record(monkeypatch, tmp_path, prefix):
    identity = "3d39cee5-b34f-43a6-8d34-d73dc6eb2298"
    executable = Path("/synthetic/bin/kiro-cli")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(kiro_session, "_cli_ancestor", lambda *, public_only=False: executable)

    def list_sessions(path, cwd):
        assert path == executable
        assert cwd == str(tmp_path.resolve())
        return json.dumps(
            [
                {
                    "cwd": cwd,
                    "complete": True,
                    "sessions": [
                        {
                            "sessionId": "sess_de8673f4-de77-493b-ab23-95e07391814b",
                            "source": "v3",
                            "executionTarget": "local",
                        },
                        {
                            "sessionId": f"sess_{identity}",
                            "source": "v3",
                            "executionTarget": "local",
                        },
                    ],
                }
            ]
        ).encode()

    monkeypatch.setattr(kiro_session, "_session_listing", list_sessions)

    assert kiro_session.calling_binding(host_session=prefix + identity).host_id == identity
    hook = io.BytesIO(
        json.dumps({"hook_event_name": "SessionStart", "session_id": f"sess_{identity}"}).encode()
    )
    assert kiro_session.calling_binding(session_start=hook).host_id == identity


@pytest.mark.parametrize(
    ("scope_changes", "record_changes"),
    [
        ({"cwd": "/different/workspace"}, {}),
        ({"complete": False}, {}),
        ({"complete": 1}, {}),
        ({}, {"sessionId": "sess_de8673f4-de77-493b-ab23-95e07391814b"}),
        ({}, {"source": "classic"}),
        ({}, {"executionTarget": "cloud"}),
    ],
)
def test_explicit_id_refuses_wrong_scope_or_record(monkeypatch, scope_changes, record_changes):
    identity = "3d39cee5-b34f-43a6-8d34-d73dc6eb2298"
    monkeypatch.setattr(
        kiro_session,
        "_cli_ancestor",
        lambda *, public_only=False: Path("/synthetic/bin/kiro-cli"),
    )

    def list_sessions(path, cwd):
        record = {
            "sessionId": f"sess_{identity}",
            "source": "v3",
            "executionTarget": "local",
            **record_changes,
        }
        scope = {"cwd": cwd, "complete": True, "sessions": [record], **scope_changes}
        return json.dumps([scope]).encode()

    monkeypatch.setattr(kiro_session, "_session_listing", list_sessions)

    with pytest.raises(kiro_session.SessionError, match="no unique local V3") as error:
        kiro_session.calling_binding(host_session=identity)
    assert identity not in str(error.value)


def test_internal_chat_helper_is_only_valid_for_hook_detection(monkeypatch):
    public = Path("/synthetic/bin/kiro-cli")
    helper = Path("/synthetic/libexec/kiro-cli-chat")
    monkeypatch.setattr(kiro_session.os, "getppid", lambda: 12)
    monkeypatch.setattr(kiro_session.os, "geteuid", lambda: 501)
    parents = {
        12: (11, 501, Path("/bin/sh")),
        11: (10, 501, helper),
        10: (1, 501, public),
    }
    monkeypatch.setattr(kiro_session, "_parent_process", parents.__getitem__)

    assert kiro_session._cli_ancestor() == helper
    assert kiro_session._cli_ancestor(public_only=True) == public

    parents[11] = (1, 501, helper)
    assert kiro_session._cli_ancestor() == helper

    with pytest.raises(kiro_session.SessionError, match="public kiro-cli terminal caller"):
        kiro_session.calling_binding(host_session="3d39cee5-b34f-43a6-8d34-d73dc6eb2298")


def test_listing_environment_drops_the_chat_own_kiro_variables(monkeypatch):
    # Found live on 5 Dec 2026: inside a Kiro chat, KIRO_SESSION_ID and its
    # siblings make `chat --list-sessions` return an empty list.
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setenv("KIRO_HOME", "/home/someone/.kiro")
    monkeypatch.setenv("KIRO_SESSION_ID", "root")
    monkeypatch.setenv("KIRO_REMOTE_SESSIONS_ENDPOINT", "https://example.invalid")
    environment = kiro_session._listing_environment()
    assert environment["HOME"] == "/home/someone"
    assert environment["KIRO_HOME"] == "/home/someone/.kiro"
    assert "KIRO_SESSION_ID" not in environment
    assert "KIRO_REMOTE_SESSIONS_ENDPOINT" not in environment
