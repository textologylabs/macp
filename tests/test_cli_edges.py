"""Mailbox recovery and compatibility at the CLI boundary."""

import fcntl
import hashlib
import json
import os
import subprocess
import time

import pytest
from mailbox_runtime import CLI
from mailbox_runtime import runtime as runtime


def historical_opening(runtime, key):
    thread, request = runtime.open(runtime.claude, runtime.codex.address)
    directory = runtime.home / "messages" / thread
    opening = directory / request
    header, body = opening.read_text().split("\n\n", 1)
    opening.write_text(f"{header}\nProject: {key}\n\n{body}")
    return thread, request, directory, opening


def test_malformed_historical_header_is_reported_without_publishing_a_reply(runtime):
    thread, request, directory, opening = historical_opening(runtime, "invalid")
    code, events = runtime.watch(runtime.codex, "--until-event", "--minutes", 0)
    assert code == 0
    assert [(event["event"], event["message"]) for event in events] == [("malformed", request)]
    runtime.call("ack", thread, "--re", request, "--text", "Reviewed", actor=runtime.codex).refusal(
        "invalid repository association", "invalid project key"
    )
    assert not (runtime.home / "projects").exists()
    assert list(directory.glob("*.md")) == [opening]


def test_conflicting_reply_scope_blocks_publication_without_recording_activity(runtime):
    key = "1" * 64
    other_key = "2" * 64
    thread, request, directory, _ = historical_opening(runtime, key)
    message = (
        runtime.call("ack", thread, "--re", request, "--text", "Reviewed", actor=runtime.codex)
        .success()
        .strip()
    )
    reply = directory / message
    assert f"Project: {key}\n" in reply.read_text()
    reply.write_text(reply.read_text().replace(f"Project: {key}", f"Project: {other_key}"))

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
    assert not (runtime.home / "projects").exists()
    assert {path.name for path in directory.glob("*.md")} == {request, message}


@pytest.mark.parametrize("damaged", [b"[", b'{"schema":2}\n'])
def test_damaged_watch_cursor_preserves_delivery_for_recovery(runtime, damaged):
    thread, request = runtime.open(runtime.claude, runtime.codex.address)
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
    thread, request = runtime.open(runtime.claude, runtime.codex.address)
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


def test_watch_reports_damaged_historical_replies_without_exposing_the_body(runtime):
    thread, request = runtime.open(runtime.claude, runtime.codex.address)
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
            actor=runtime.codex,
        )
        .success()
        .strip()
    )
    reply = runtime.home / "messages" / thread / answer
    original = reply.read_text()
    for replacements, kind in (
        ([("MACP: 2.1", "MACP: 2.2")], "version"),
        ([("Type: answer\n", "")], "malformed"),
        ([("Complete: true", "Complete: false")], "malformed"),
        ([("From-Title: alpha", "From-Title: invalid\x01")], "malformed"),
        ([("Type: answer", "Type: progress"), ("Complete: true", "Complete: false")], "malformed"),
        ([("MACP: 2.1", "MACP: 1.0"), ("Type: answer\n", "")], "malformed"),
    ):
        data = original
        for old, new in replacements:
            assert old in data
            data = data.replace(old, new)
        reply.write_text(data)
        result = runtime.call("watch", "--minutes", 0, actor=runtime.claude)
        assert result.code == 0 and runtime.body.read_text().strip() not in result.out
        events = [json.loads(line) for line in result.out.splitlines()]
        assert any(item["event"] == kind and item.get("message") == answer for item in events), (
            replacements,
            events,
        )
