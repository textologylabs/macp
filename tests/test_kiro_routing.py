"""Kiro routing through the public CLI with synthetic caller identity."""

import json
import re
import sys

import mailbox_runtime
import pytest
from mailbox_runtime import Session
from mailbox_runtime import runtime as runtime

NATIVE_ID = "eeb93625-5fc2-46de-835a-93272967b87f"
TITLE = "Kiro routing fixture"
REGISTRATION = ("register", "--as", "kiro", "--title", TITLE)
HOST_REGISTRATION = (*REGISTRATION, "--detect-host", "--kiro-session-start")


def register_kiro(runtime, command=HOST_REGISTRATION):
    issued = runtime.call(*command, "--json").data()
    address, token = issued["address"], issued["token"]
    if not re.fullmatch(r"kiro:[0-9a-f]{32}", address) or not re.fullmatch(r"[0-9a-f]{32}", token):
        pytest.fail("Kiro registration did not issue a canonical route and token", pytrace=False)
    runtime.tokens.add(token)
    return Session(address, token)


@pytest.fixture
def kiro_cli(runtime, monkeypatch):
    def install(*, executable_name="chat-cli-3.8.2", hook_event="SessionStart"):
        account = runtime.directory / "synthetic-account"
        installed = account / ".local" / "bin" / "kiro-cli"
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.write_text("#!/bin/sh\n")
        installed.chmod(0o700)
        executable = runtime.directory / executable_name
        if executable != installed and not executable.exists():
            if executable_name == "chat-cli-3.8.2":
                executable.hardlink_to(installed)
            else:
                executable.write_text("#!/bin/sh\n")
                executable.chmod(0o700)
        hook = json.dumps(
            {"hook_event_name": hook_event, "session_id": f"sess_{NATIVE_ID}"}
        ).encode()
        listing = json.dumps(
            [
                {
                    "cwd": str(runtime.directory),
                    "complete": True,
                    "sessions": [
                        {
                            "sessionId": f"sess_{NATIVE_ID}",
                            "source": "v3",
                            "executionTarget": "local",
                        }
                    ],
                }
            ]
        ).encode()
        driver = (
            "import io, os, sys\n"
            "from pathlib import Path\n"
            "from types import SimpleNamespace\n"
            "from macp import cli, kiro_session\n"
            "kiro_session._SYSTEM_BIN_DIRS = ()\n"
            f"kiro_session.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(account)!r})\n"
            f"sys.stdin = io.TextIOWrapper(io.BytesIO({hook!r}))\n"
            "kiro_session._parent_process = lambda pid: "
            f"(1, os.geteuid(), Path({str(executable)!r}))\n"
            "def native_listing(path, cwd):\n"
            f"    assert path == Path({str(installed)!r}) and cwd == {str(runtime.directory)!r}\n"
            f"    return {listing!r}\n"
            "kiro_session._session_listing = native_listing\n"
            "sys.exit(cli.main())\n"
        )
        monkeypatch.setattr(mailbox_runtime, "CLI", [sys.executable, "-c", driver])

    return install


@pytest.fixture
def kiro(runtime, kiro_cli):
    kiro_cli()
    return register_kiro(runtime)


def kiro_sessions(runtime):
    result = runtime.call("sessions", "--json").success()
    if NATIVE_ID in result:
        pytest.fail("Session listing exposed a native session ID", pytrace=False)
    return [row for row in json.loads(result) if row["agent"] == "kiro"]


def test_hosted_kiro_registration_renews_and_displaces_old_generation(runtime, kiro):
    (row,) = kiro_sessions(runtime)
    if row["address"] != kiro.address:
        pytest.fail("Session listing returned the wrong Kiro route", pytrace=False)
    assert row["title"] == TITLE and row["status"] == "live"
    record = runtime.record_path(kiro)
    original = json.loads(record.read_text())
    assert original["agent"] == "kiro"
    runtime.call(*HOST_REGISTRATION).refusal("existing token", "credential")

    runtime.age_registration(kiro)
    assert kiro_sessions(runtime)[0]["status"] == "idle"
    runtime.call("register", actor=kiro).success()
    if json.loads(runtime.record_path(kiro).read_text())["generation"] != original["generation"]:
        pytest.fail("Authenticated renewal changed the registration generation", pytrace=False)
    assert kiro_sessions(runtime)[0]["status"] == "live"

    runtime.age_registration(kiro)
    replacement = register_kiro(runtime)
    if replacement.address != kiro.address or replacement.token == kiro.token:
        pytest.fail(
            "Hosted return failed to preserve the route and rotate its token", pytrace=False
        )
    runtime.call("register", actor=kiro).refusal("displaced", "token", "generation")
    runtime.call("register", actor=replacement).success()


def test_kiro_explicit_native_id_forms_resolve_the_hook_route(runtime, kiro):
    for identity in (f"sess_{NATIVE_ID}", NATIVE_ID):
        runtime.age_registration(kiro)
        explicit = register_kiro(runtime, (*REGISTRATION, "--host-session", identity))
        if explicit.address != kiro.address:
            pytest.fail("Explicit native lookup reserved a different Kiro route", pytrace=False)
        kiro = explicit

    runtime.call("register", "--title", "Returned to Kiro", actor=kiro).success()
    (row,) = kiro_sessions(runtime)
    if row["address"] != kiro.address:
        pytest.fail("The renewed Kiro session lost its route", pytrace=False)
    assert row["title"] == "Returned to Kiro" and row["status"] == "live"


def test_kiro_session_start_requires_cli_ancestry_and_start_event(runtime, kiro_cli):
    for fixture, diagnostic in (
        ({"executable_name": "kiro"}, "local terminal CLI caller"),
        ({"hook_event": "Stop"}, "SessionStart hook event"),
    ):
        kiro_cli(**fixture)
        refused = runtime.call(*HOST_REGISTRATION)
        if refused.code == 0 or refused.out or NATIVE_ID in refused.err:
            pytest.fail("Unverified hook input exposed registration evidence", pytrace=False)
        refused.refusal(diagnostic)
    assert not kiro_sessions(runtime)


def test_kiro_session_start_flag_requires_new_kiro_detection(runtime, kiro_cli):
    kiro_cli()
    for options in (
        (*REGISTRATION, "--kiro-session-start"),
        (*REGISTRATION, "--host-session", NATIVE_ID, "--kiro-session-start"),
        ("register", "--as", "claude", "--title", TITLE, "--detect-host", "--kiro-session-start"),
    ):
        refused = runtime.call(*options)
        if refused.code == 0 or refused.out or NATIVE_ID in refused.err:
            pytest.fail("Misused hook flag exposed registration evidence", pytrace=False)
        refused.refusal("only for new --as kiro --detect-host registrations")
    assert not kiro_sessions(runtime)


@pytest.mark.parametrize("suffix", ["work-review", "a" * 31, "A" * 32])
def test_open_rejects_malformed_kiro_address(runtime, suffix):
    result = runtime.call(
        "open",
        "--to",
        f"kiro:{suffix}",
        "--topic",
        "invalid-kiro-target",
        "--body-file",
        runtime.body,
        actor=runtime.claude,
    )
    assert result.code == 2
    result.refusal("canonical MACP session")


def test_root_kiro_environment_cannot_register_a_conversation(runtime):
    env = {"KIRO_SESSION_ID": NATIVE_ID, "KIRO_HOME": str(runtime.directory / "kiro-home")}
    for selector in (("--detect-host",), ("--host-session", NATIVE_ID)):
        result = runtime.call("register", "--as", "kiro", "--title", TITLE, *selector, env=env)
        if NATIVE_ID in result.out or NATIVE_ID in result.err:
            pytest.fail("Rejected registration exposed a native session ID", pytrace=False)
        result.refusal("verif")
    assert not kiro_sessions(runtime)


def test_test_only_kiro_registration_still_requires_verified_binding(runtime):
    refused = runtime.call("register", "--as", "kiro", "--title", TITLE, "--test-only", "--json")
    if refused.code == 0 or refused.out:
        pytest.fail("Unverified test-only registration produced a Kiro credential", pytrace=False)
    refused.refusal("verified", "--detect-host", "--host-session")
    assert not kiro_sessions(runtime)


def test_migration_marker_cannot_name_kiro_as_a_20_actor(runtime):
    marker = runtime.home / "routing" / "control.json"
    historical = json.loads(marker.read_bytes())
    historical.update(
        source="2.0",
        actor={"address": "claude:operator", "generation": "a" * 64, "liveness": 1},
    )
    marker.write_text(json.dumps(historical))
    assert runtime.call("routing", "status", "--json").data()["mode"] == "current"

    historical["actor"]["address"] = f"kiro:{'b' * 32}"
    damaged = json.dumps(historical).encode()
    marker.write_bytes(damaged)
    runtime.call("routing", "status", "--json").refusal("guarded state", "routing marker")
    refused = runtime.call("register", "--as", "codex", "--title", "Another", "--json")
    if refused.code == 0 or refused.out:
        pytest.fail("A malformed migration marker allowed registration", pytrace=False)
    refused.refusal("guarded state", "routing marker")
    assert marker.read_bytes() == damaged
    assert len(list((runtime.home / "agent-sessions" / "2.1").glob("codex-*.json"))) == 1


def watch_thread(runtime, actor, thread):
    code, events = runtime.watch(actor, "--minutes", 0)
    assert code == 0
    return [item for item in events if item.get("thread") == thread]


@pytest.mark.parametrize("peer", ["claude", "codex"])
@pytest.mark.parametrize("outbound", [False, True], ids=["to-kiro", "from-kiro"])
def test_kiro_request_ack_answer_close(runtime, kiro, peer, outbound):
    other = getattr(runtime, peer)
    sender, recipient = (kiro, other) if outbound else (other, kiro)
    thread, request = runtime.open(sender, recipient.address)

    (delivery,) = watch_thread(runtime, recipient, thread)
    assert delivery["event"] == "request" and delivery["message"] == request
    assert delivery["claim_required"] is False
    runtime.call("ack", thread, "--re", request, "--text", "Received", actor=recipient).success()
    (ack,) = watch_thread(runtime, sender, thread)
    assert (ack["event"], ack["type"], ack["re"]) == ("reply", "ack", request)

    answer = (
        runtime.call(
            "send",
            thread,
            "--re",
            request,
            "--type",
            "answer",
            "--body-file",
            runtime.body,
            actor=recipient,
        )
        .success()
        .strip()
    )
    (reply,) = watch_thread(runtime, sender, thread)
    assert (reply["event"], reply["type"], reply["re"], reply["message"]) == (
        "reply",
        "answer",
        request,
        answer,
    )

    runtime.call("close", thread, "--body-file", runtime.body, actor=sender).success()
    (closed,) = watch_thread(runtime, recipient, thread + ".closed")
    assert closed["event"] == "close"
    assert (runtime.home / "messages" / (thread + ".closed")).is_dir()
