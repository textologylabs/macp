"""The public CLI exchanges mail independently of the participants' workspaces."""

import hashlib
import json
import os
import subprocess

import pytest
from mailbox_runtime import Session, utc_before
from mailbox_runtime import runtime as runtime


def test_agents_can_exchange_mail_in_one_checkout_or_outside_git(runtime):
    checkout = runtime.directory / "checkout"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    # Detect a Git probe even if the caller silently ignores its failure.
    commands = runtime.directory / "commands"
    commands.mkdir()
    git = commands / "git"
    git.write_text('#!/bin/sh\ntouch "$PROBE_MARK"\nexit 1\n')
    git.chmod(0o755)
    probe = runtime.directory / "git-was-called"
    runtime.env.update(PATH=str(commands) + os.pathsep + os.environ["PATH"], PROBE_MARK=str(probe))
    author = runtime.register("claude:author", cwd=checkout)
    reviewer = runtime.register("codex:reviewer", cwd=checkout)
    assert author.address != reviewer.address
    for sender, receiver, cwd in (
        (author, reviewer, checkout),
        (reviewer, author, runtime.directory),
    ):
        thread, request = runtime.open(sender, receiver.address, cwd=cwd)
        opening = (runtime.home / "messages" / thread / request).read_text()
        assert "MACP: 2.1\n" in opening and "Project:" not in opening
        code, events = runtime.watch(receiver, "--until-event", "--minutes", 0, cwd=checkout)
        assert code == 0
        assert any(item.get("message") == request for item in events)
        runtime.call("ack", thread, "--re", request, "--text", "Received", actor=receiver).success()
    assert not probe.exists()
    for name in ("projects", "transactions", "active-agent.json", "seat", "roster", "activity"):
        assert not (runtime.home / name).exists()


def test_existing_authority_neither_routes_nor_blocks_mail(runtime):
    paths = [
        "active-agent.json",
        "seat",
        "roster",
        "handover/ALPHA.md",
        "projects/old/ownership.json",
        "projects/old/claims/old.json",
        "projects/old/activity/old.json",
        "transactions/active/pending/manifest.json",
    ]
    originals = {}
    for name in paths:
        path = runtime.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        originals[path] = f"incomplete legacy data: {name}\n".encode()
        path.write_bytes(originals[path])
    actor = runtime.register("codex:reader")
    runtime.age_registration(actor)
    runtime.call("register", actor=actor).success()
    thread, request = runtime.open(runtime.claude, actor.address)
    code, events = runtime.watch(actor, "--until-event", "--minutes", 0)
    assert code == 0 and [(item["event"], item["message"]) for item in events] == [
        ("request", request)
    ]
    runtime.call("ack", thread, "--re", request, "--text", "Received", actor=actor).success()
    runtime.call("clean", actor=runtime.claude).success()
    assert {p: p.read_bytes() for p in originals} == originals
    assert {p for p in (runtime.home / "projects").rglob("*") if p.is_file()} <= originals.keys()


@pytest.mark.parametrize(
    "command", ["active", "repo", "switch", "handover", "seat", "migrate", "who"]
)
def test_retired_commands_fail_at_parse_time(runtime, command):
    result = runtime.call(command)
    assert result.code == 2 and "invalid choice" in result.err


def test_retired_scope_options_fail_at_parse_time(runtime):
    for command in (
        ("register", "--as", "claude", "--title", "Reader", "--project", runtime.directory),
        ("open", "--global"),
        ("open", "--project", runtime.directory),
    ):
        if command[0] == "open":
            result = runtime.call(
                *command,
                "--to",
                runtime.codex.address,
                "--topic",
                "test",
                "--body-file",
                runtime.body,
                actor=runtime.claude,
            )
        else:
            result = runtime.call(*command)
        assert result.code == 2 and "unrecognized arguments" in result.err


def test_21_scoped_registration_and_delivered_cursor_still_work(runtime):
    # Exact 2.1 registration and reservation shapes. The old project field is opaque.
    token = os.urandom(16).hex()
    identifier = "a" * 32
    actor = Session(f"codex:{identifier}", token)
    runtime.tokens.add(token)
    generation = hashlib.sha256(token.encode()).hexdigest()
    slot = f"codex-{identifier}.json"
    stamp = utc_before(10)
    record = {
        "address": actor.address,
        "agent": "codex",
        "name": "Returning",
        "macp": "2.1",
        "started": stamp,
        "last-scan": stamp,
        "liveness": "1",
        "generation": generation,
        "token": token,
        "test-only": "false",
        "project": "1" * 64,
    }
    reservation = {
        "schema": 1,
        "address": actor.address,
        "title": "Returning",
        "status": "idle",
        "binding": None,
        "observation": None,
    }
    (runtime.home / "agent-sessions" / "2.1" / slot).write_text(json.dumps(record))
    route = runtime.home / "routing" / "ids" / slot
    route.write_text(json.dumps(reservation))
    original_route = route.read_bytes()
    thread, request = runtime.open(runtime.claude, actor.address)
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
            actor=actor,
        )
        .success()
        .strip()
    )
    # Before upgrade, this registration already consumed that reply.
    cursor = runtime.home / "state" / "2.1" / runtime.record_path(runtime.claude).name
    cursor.parent.mkdir(parents=True)
    cursor.write_text(
        json.dumps(
            {
                "schema": 1,
                "generation": hashlib.sha256(runtime.claude.token.encode()).hexdigest(),
                "delivered": [f"{thread}/{answer}/reply"],
                "timers": {},
            }
        )
    )
    code, notices = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 124 and [entry["event"] for entry in notices] == ["timeout"]
    assert route.read_bytes() == original_route
    assert not (runtime.home / "projects").exists()
