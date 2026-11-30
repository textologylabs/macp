import json
from uuid import uuid4

import probe
import pytest


def codex_stream(identifier, answer):
    return "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started", "thread_id": str(identifier)},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
            {"type": "turn.completed"},
        )
    )


def claude_result(identifier, answer):
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "num_turns": 1,
            "session_id": str(identifier),
            "result": answer,
        }
    )


@pytest.mark.parametrize(
    "host,encoder,selector",
    [("codex", codex_stream, "resume"), ("claude", claude_result, "--resume")],
)
@pytest.mark.parametrize("change_id", [False, True])
def test_challenge_round_trip(host, encoder, selector, change_id, monkeypatch, tmp_path):
    ids = []
    nonces = []

    def fake_invoke(argv, cwd, env):
        assert cwd == tmp_path
        assert env == {}
        if not ids:
            if host == "claude":
                identifier = argv[argv.index("--session-id") + 1]
            else:
                identifier = str(uuid4())
            ids.append(identifier)
            nonces.append(argv[-1].split()[-1])
            return encoder(identifier, "READY " + nonces[-1])
        assert argv[-2] == ids[0]
        assert selector in argv
        assert nonces[-1] not in argv[-1]
        ids.append(str(uuid4()) if change_id else ids[0])
        return encoder(ids[1], "RESUMED " + nonces[-1])

    monkeypatch.setattr(probe, "invoke", fake_invoke)
    for _ in range(2):
        if change_id:
            with pytest.raises(probe.ProbeError, match="resumed-id-mismatch"):
                probe.round_trip(host, host, tmp_path, {})
        else:
            probe.round_trip(host, host, tmp_path, {})
        assert len(ids) == 2
        ids.clear()
    assert nonces[0] != nonces[1]


@pytest.mark.parametrize(
    "verify,encoder",
    [(probe.codex_reply, codex_stream), (probe.claude_reply, claude_result)],
)
def test_reply_requires_native_id_and_exact_text(verify, encoder):
    with pytest.raises(probe.ProbeError):
        verify(encoder("same-title", "expected"), "expected")
    with pytest.raises(probe.ProbeError):
        verify(encoder(uuid4(), "wrong"), "expected")


def test_codex_rejects_tool_item_and_incomplete_turn():
    raw = codex_stream(uuid4(), "expected")
    with pytest.raises(probe.ProbeError):
        probe.codex_reply(raw.replace("agent_message", "command_execution"), "expected")
    with pytest.raises(probe.ProbeError):
        probe.codex_reply("\n".join(raw.splitlines()[:-1]), "expected")


def test_claude_rejects_bad_exit_and_extra_turns():
    raw = claude_result(uuid4(), "expected")
    for changed in ("is_error", "num_turns"):
        result = json.loads(raw)
        result[changed] = True if changed == "is_error" else 2
        with pytest.raises(probe.ProbeError):
            probe.claude_reply(json.dumps(result), "expected")


@pytest.mark.parametrize("host", probe.VERSIONS)
def test_offline_checks_dont_send_prompts_or_pass_parent_credentials(host, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "parent-test-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-test-value")
    monkeypatch.setattr(probe.shutil, "which", lambda _: "/bin/pwd")

    def offline_invoke(argv, cwd, env, timeout):
        assert argv[-1] in {"--help", "--version"}
        assert not set(env) & set(probe.KEYS.values())
        assert cwd.parent == probe.Path(env["HOME"])
        if argv[-1] == "--version":
            return probe.VERSIONS[host]
        return " ".join(next(flags for args, flags in probe.HELP_FLAGS[host] if args == argv[1:]))

    monkeypatch.setattr(probe, "invoke", offline_invoke)
    assert probe.run(host, live=False) == {
        "version": probe.VERSIONS[host],
        "advertised_flags": True,
        "status": "discovery-only",
    }


@pytest.mark.parametrize(
    "host,status",
    [
        ("codex", "scoped-api-credential-unavailable"),
        ("claude", "scoped-api-credential-unavailable"),
        ("kiro-cli", "live-isolation-unverified"),
    ],
)
def test_live_preflight_refuses_if_safety_prerequisites_missing(host, status, monkeypatch):
    monkeypatch.setattr(probe.shutil, "which", lambda _: "/bin/pwd")
    monkeypatch.setattr(
        probe, "discover", lambda *args: {"version": probe.VERSIONS[host], "advertised_flags": True}
    )
    for key in probe.KEYS.values():
        monkeypatch.delenv(key, raising=False)

    def unexpected_invoke(*args):
        pytest.fail("live subprocess started")

    monkeypatch.setattr(probe, "invoke", unexpected_invoke)
    with pytest.raises(probe.ProbeError, match=status):
        probe.run(host, live=True)
