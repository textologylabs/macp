import json
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from macpd.adapters import connected_host

SESSION = str(uuid4())
PRIVATE = "private prompt and prior model output"
BINARY = Path("/test/verified-host")


def _claude_result(session=SESSION):
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "num_turns": 1,
            "session_id": session,
            "result": PRIVATE,
        }
    ).encode()


def _codex_result(session=SESSION, *, item_kind="agent_message", terminal="turn.completed"):
    return "\n".join(
        map(
            json.dumps,
            [
                {"type": "thread.started", "thread_id": session},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": item_kind, "text": PRIVATE}},
                {"type": terminal},
            ],
        )
    ).encode()


@pytest.mark.parametrize("host,output", [("claude", _claude_result()), ("codex", _codex_result())])
def test_resume_exact_host_with_one_tool_disabled_process(monkeypatch, tmp_path, host, output):
    home = tmp_path / "native-home"
    monkeypatch.setattr(connected_host, "_home", lambda: home)
    monkeypatch.setattr(connected_host, "_binary", lambda kind: BINARY if kind == host else None)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[0] == str(BINARY)
        assert kwargs["cwd"] == tmp_path
        assert PRIVATE not in argv
        assert kwargs["input"] == PRIVATE.encode()
        assert kwargs["env"]["HOME"] == str(home)
        assert kwargs["env"]["PATH"] == "/usr/bin:/bin"
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["timeout"] == 90
        if host == "claude":
            assert argv[-2:] == ["--resume", SESSION]
            assert argv[argv.index("--tools") + 1] == ""
            assert argv[argv.index("--permission-prompts") + 1] == "none"
            assert "--safe-mode" in argv and "--strict-mcp-config" in argv
            assert "--bare" not in argv
        else:
            assert argv[-2:] == [SESSION, "-"]
            assert argv[1:7] == ["-s", "read-only", "-a", "never", "exec", "resume"]
            assert "--ignore-user-config" in argv and "--ignore-rules" in argv
            assert "shell_tool" in argv and 'web_search="disabled"' in argv
        return subprocess.CompletedProcess(argv, 0, output)

    monkeypatch.setattr(subprocess, "run", run)
    assert connected_host.delivery_mode(host) == "resume"
    assert connected_host.delivery_mode("kiro") == "manual"
    connected_host.deliver(host, SESSION, tmp_path, PRIVATE)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "host,output",
    [
        ("claude", _claude_result(str(uuid4()))),
        ("claude", b"not JSON"),
        ("codex", _codex_result(str(uuid4()))),
        ("codex", _codex_result(item_kind="command_execution")),
        ("codex", _codex_result(terminal="turn.failed")),
    ],
)
def test_delivery_rejects_unverified_completion(monkeypatch, tmp_path, host, output):
    monkeypatch.setattr(connected_host, "_binary", lambda _: BINARY)
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, output)
    )
    with pytest.raises(connected_host.DeliveryError, match="^host-delivery-unverified$"):
        connected_host.deliver(host, SESSION, tmp_path, PRIVATE)


def test_delivery_timeout_and_exit_responses_are_redacted_and_never_retried(monkeypatch, tmp_path):
    monkeypatch.setattr(connected_host, "_binary", lambda _: BINARY)
    calls = []

    def fail(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=PRIVATE.encode())
        return subprocess.CompletedProcess(argv, 1, PRIVATE.encode())

    monkeypatch.setattr(subprocess, "run", fail)
    for attempts, code in [(1, "host-delivery-timeout"), (2, "host-delivery-exit-failed")]:
        with pytest.raises(connected_host.DeliveryError) as error:
            connected_host.deliver("claude", SESSION, tmp_path, PRIVATE)
        assert error.value.code == code
        assert str(error.value) == code
        assert len(calls) == attempts


def test_delivery_rejects_invalid_selector_before_launch(monkeypatch, tmp_path):
    monkeypatch.setattr(connected_host, "_binary", lambda _: BINARY)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("launch attempted"))
    for selector in ("title", "--continue", "00000000-0000-0000-0000-000000000000"):
        with pytest.raises(connected_host.DeliveryError, match="^host-invalid-delivery-input$"):
            connected_host.deliver("claude", selector, tmp_path, PRIVATE)


def test_binary_discovery_ignores_path_workspace_and_unreviewed_versions(monkeypatch, tmp_path):
    home = tmp_path / "empty-home"
    monkeypatch.setattr(connected_host, "_home", lambda: home)
    monkeypatch.setenv("PATH", str(tmp_path))
    for host in ("claude", "codex", "kiro"):
        decoy = tmp_path / host
        decoy.write_text("an unrelated executable")
        decoy.chmod(0o755)
        assert connected_host.delivery_mode(host) == "manual"

    launcher = home / ".local" / "bin" / "claude"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(tmp_path / "claude")
    assert connected_host.delivery_mode("claude") == "manual"
    with pytest.raises(connected_host.DeliveryError, match="^host-manual-delivery$"):
        connected_host.deliver("claude", SESSION, tmp_path, PRIVATE)
