"""CLI recovery and scope guards at the local runtime boundary."""

import fcntl
import hashlib
import json
import os
import subprocess
import time

import pytest
from test_projects import CLI, activity_file, age_writer, stopped_take, utc_before
from test_projects import runtime as runtime


def test_explicit_project_link_rejects_a_non_repository(runtime):
    runtime.call(
        "open",
        "--to",
        runtime.codex.address,
        "--topic",
        "explicit-link",
        "--body-file",
        runtime.body,
        "--project",
        runtime.directory,
        actor=runtime.claude,
    ).refusal("git repository")
    assert not (runtime.home / "messages").exists()


def test_token_refresh_does_not_veto_a_stopped_writer_transfer(runtime):
    project = runtime.init("refresh-liveness-only")
    writer = runtime.register("claude:writer", project=project)
    runtime.claim(project, writer).success()
    age_writer(runtime, project, writer)
    cutoff = utc_before(30)
    marker = activity_file(runtime, project, writer)
    before = marker.read_bytes()

    runtime.call("register", actor=writer).success()
    assert marker.read_bytes() == before
    stopped_take(runtime, project, cutoff, "--stopped-session", writer.address).success()
    assert runtime.status(project)["owner"] == "codex"


def test_token_refresh_keeps_global_mail_available_with_damaged_repo_activity(runtime):
    project = runtime.init("damaged-activity")
    recipient = runtime.register("codex:reviewer", project=project)
    runtime.age_registration(recipient)
    record = runtime.record_path(recipient)
    marker = activity_file(runtime, project, recipient)
    damaged = b"{damaged evidence\n"
    marker.write_bytes(damaged)

    runtime.call("register", actor=recipient).success()
    assert json.loads(record.read_text())["liveness"] == "2"
    assert marker.read_bytes() == damaged
    thread, request = runtime.open(runtime.claude, recipient.address, "--global")
    code, events = runtime.watch(recipient, "--until-event", "--minutes", 0)
    assert code == 0
    assert [(event["event"], event["thread"], event["message"]) for event in events] == [
        ("request", thread, request)
    ]


def test_malformed_opening_scope_cannot_downgrade_a_reply_to_global(runtime):
    project = runtime.init("malformed-scope")
    thread, request = runtime.open(runtime.claude, runtime.codex.address, "--project", project)
    directory = runtime.home / "messages" / thread
    opening = directory / request
    key = runtime.status(project)["project"]
    opening.write_text(opening.read_text().replace(f"Project: {key}", "Project: invalid"))

    code, events = runtime.watch(runtime.codex, "--until-event", "--minutes", 0)
    assert code == 0
    assert [(event["event"], event["message"]) for event in events] == [("malformed", request)]
    runtime.call("ack", thread, "--re", request, "--text", "Reviewed", actor=runtime.codex).refusal(
        "invalid repository association", "invalid project key"
    )
    assert not activity_file(runtime, project, runtime.codex).exists()
    assert list(directory.glob("*.md")) == [opening]


def test_conflicting_reply_scope_blocks_publication_without_recording_activity(runtime):
    project = runtime.init("original-scope")
    other = runtime.init("different-scope")
    thread, request = runtime.open(runtime.claude, runtime.codex.address, "--project", project)
    directory = runtime.home / "messages" / thread
    message = (
        runtime.call("ack", thread, "--re", request, "--text", "Reviewed", actor=runtime.codex)
        .success()
        .strip()
    )
    reply = directory / message
    key = runtime.status(project)["project"]
    other_key = runtime.status(other)["project"]
    reply.write_text(reply.read_text().replace(f"Project: {key}", f"Project: {other_key}"))
    marker = activity_file(runtime, project, runtime.claude)
    evidence = marker.read_bytes()

    runtime.call(
        "send",
        thread,
        "--re",
        request,
        "--type",
        "request",
        "--body-file",
        runtime.body,
        actor=runtime.claude,
    ).refusal("differs from the opening message")
    assert marker.read_bytes() == evidence
    assert not activity_file(runtime, other, runtime.claude).exists()
    assert {path.name for path in directory.glob("*.md")} == {request, message}


@pytest.mark.parametrize("damaged", [b"[", b'{"schema":2}\n'])
def test_damaged_watch_cursor_preserves_delivery_for_recovery(runtime, damaged):
    thread, request = runtime.open(runtime.claude, runtime.codex.address, "--global")
    state = runtime.home / "state" / "2.1"
    state.mkdir(parents=True)
    cursor = state / runtime.record_path(runtime.codex).name
    cursor.write_bytes(damaged)

    code, events = runtime.watch(runtime.codex, "--until-event", "--minutes", 0)
    assert code == 3
    assert [event["event"] for event in events] == ["error"]
    assert cursor.read_bytes() == damaged
    cursor.unlink()
    code, events = runtime.watch(runtime.codex, "--until-event", "--minutes", 0)
    assert code == 0
    assert [(event["event"], event["thread"], event["message"]) for event in events] == [
        ("request", thread, request)
    ]


def test_clean_removes_an_old_delivery_lock_after_its_holder_exits(runtime):
    watcher = runtime.register("codex:retired")
    assert runtime.watch(watcher, "--minutes", 0)[0] == 0
    fingerprint = hashlib.sha256(watcher.token.encode()).hexdigest()
    lock = runtime.home / "state" / "2.1" / f".watch-{fingerprint}.lock"
    runtime.call("unregister", actor=watcher).success()
    stale = time.time() - 25 * 3600
    os.utime(lock, (stale, stale))
    with lock.open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        runtime.call("clean", actor=runtime.claude).success()
        assert lock.exists()
    runtime.call("clean", actor=runtime.claude).success()
    assert not lock.exists()


def test_broken_watch_stdout_does_not_acknowledge_a_reply(runtime):
    thread, request = runtime.open(runtime.claude, runtime.codex.address, "--global")
    message = (
        runtime.call(
            "send",
            thread,
            "--re",
            request,
            "--type",
            "answer",
            "--body-file",
            runtime.body,
            actor=runtime.codex,
        )
        .success()
        .strip()
    )
    missing_reader, writer = os.pipe()
    os.close(missing_reader)
    try:
        result = subprocess.run(
            [
                *CLI,
                "watch",
                "--until-event",
                "--minutes",
                "0",
                "--as",
                runtime.claude.address,
                "--token",
                runtime.claude.token,
            ],
            cwd=runtime.directory,
            env=runtime.env,
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=16,
        )
    finally:
        os.close(writer)
    assert result.returncode == 3
    assert result.stderr == b""
    cursor = runtime.home / "state" / "2.1" / runtime.record_path(runtime.claude).name
    assert not cursor.exists()

    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 0
    assert [(event["event"], event["message"]) for event in events] == [("reply", message)]
    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 124 and [event["event"] for event in events] == ["timeout"]
