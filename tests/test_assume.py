"""MACP 1.3 one-sided ownership transfers in isolated runtime homes."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from test_switches import (
    CARRIED,
    CRASH_CODE,
    INITIAL_SEAT,
    Registration,
    canonical,
    earlier,
    plan_for,
    proof_for,
    receipt_payload,
)
from test_switches import runtime as runtime


def assume(
    runtime,
    actor=None,
    *,
    coordinator="ALPHA",
    confirmation=None,
    body=None,
    operator_confirmed=True,
    stopped_sessions=(),
    revision=None,
    crash=None,
):
    flags = ("--operator-confirmed",) if operator_confirmed else ()
    for address in stopped_sessions:
        flags += ("--stopped-session", address)
    return runtime.mutate(
        actor or runtime.codex,
        "seat",
        "assume",
        "--coordinator",
        coordinator,
        "--outgoing-stopped-at",
        confirmation if confirmation is not None else earlier(30),
        "--body-file",
        body or runtime.body,
        *flags,
        revision=revision,
        crash=crash,
    )


def activity_path(runtime, actor):
    return runtime.home / "activity" / actor.address.split(":", 1)[0]


def backdate(runtime, actor, when):
    runtime.change_registration_time(actor, when)
    activity = activity_path(runtime, actor)
    if activity.exists():
        marker = json.loads(activity.read_bytes())
        marker["at"] = when
        activity.write_text(json.dumps(marker) + "\n")


def stopped(runtime, actor=None):
    backdate(runtime, actor or runtime.claude, earlier(120))
    return earlier(30)


def record_path(runtime, address):
    agent, name = address.split(":", 1)
    return runtime.home / "agent-sessions" / f"{agent}-{name}"


def inspect_manifest(runtime, number):
    return json.loads((runtime.home / "switches" / str(number) / "manifest.json").read_bytes())


def assert_header(runtime, number, name, direction, confirmation):
    header, _, content = (runtime.handover / f"{name}.md").read_bytes().partition(b"\n")
    assert header.decode() == (
        f"switch: {number} · seat: {name} · {direction} · status: "
        f"no live session, confirmed by the operator at {confirmation}"
    )
    return content


def test_assume_with_outgoing_session_absent_creates_every_handover_and_receives(runtime):
    confirmation = stopped(runtime)
    record_path(runtime, runtime.claude.address).unlink()
    observed = b"Scratch branch main; no owners reported outstanding work.\r\n"
    body = runtime.file("observed.md", observed)
    original = runtime.status()
    result = json.loads(assume(runtime, body=body, confirmation=confirmation).success())
    assert result == runtime.status()
    assert result["revision"] == original["revision"] + 1
    assert result["switch"] == 1
    assert result["seat"].startswith("owner: codex · switch 1 · coordinator ALPHA")
    assert result["pending"] is None
    assert result["releases"] == {"ALPHA": "released", "BETA": "released"}
    assert (runtime.home / "switches" / "1" / "roster").read_bytes() == runtime.roster.read_bytes()
    manifest = inspect_manifest(runtime, 1)
    assert manifest["kind"] == "assumed"
    assert manifest["outgoing_stopped_at"] == confirmation
    assert (manifest["outgoing"], manifest["incoming"]) == ("claude", "codex")
    for seat in ("ALPHA", "BETA"):
        assert assert_header(runtime, 1, seat, "claude -> codex", confirmation) == observed
    assert "must receive" in runtime.who(runtime.codex)
    runtime.receive(runtime.codex, "ALPHA", 1).success()
    assert runtime.status()["releases"] == {"ALPHA": "received", "BETA": "released"}
    assert "drives" in runtime.who(runtime.codex)
    assert runtime.receipt(1, "ALPHA").is_file()
    assert not (runtime.handover / "ALPHA.md").exists()
    runtime.abort(runtime.codex, 1).refusal()
    assert runtime.status()["seat"].startswith("owner: codex")


def test_assume_allows_registration_timestamp_equal_to_confirmation_and_keeps_exact_retry(runtime):
    confirmation = earlier(30)
    backdate(runtime, runtime.claude, confirmation)
    initial_revision = runtime.status()["revision"]
    assume(runtime, confirmation=confirmation, revision=initial_revision).success()
    final = runtime.status()
    assert final["revision"] == initial_revision + 1
    retry = assume(runtime, confirmation=confirmation, revision=initial_revision).success()
    assert json.loads(retry) == final
    assert runtime.status() == final
    different = runtime.file("different.md", b"Different observed facts.\n")
    assume(runtime, confirmation=confirmation, revision=initial_revision, body=different).refusal()
    assert runtime.status() == final


def test_assume_refuses_owner_stale_revision_seat_mismatch_and_missing_confirmation(runtime):
    confirmation = stopped(runtime)
    baseline = runtime.status()
    assume(runtime, runtime.claude, confirmation=confirmation).refusal("owner", "incoming")
    assume(runtime, confirmation=confirmation, revision=57).refusal("revision")
    assume(runtime, confirmation=confirmation, coordinator="BETA").refusal("coordinator", "seat")
    assume(runtime, confirmation=confirmation, operator_confirmed=False).refusal("confirm")
    assert runtime.status() == baseline
    assert not tuple(runtime.handover.iterdir())


def test_assume_requires_unique_live_named_non_test_registration_with_correct_root(runtime):
    confirmation = stopped(runtime)
    before = runtime.status()
    alias = Registration("codex.ALPHA", runtime.codex.token)
    invalid = Registration("codex:alpha", "not-a-real-registration")
    observer = runtime.register("codex:observer", test_only=True)
    outsider = runtime.register("codex:outsider", "GAMMA")
    for actor in (alias, invalid, observer, outsider):
        assume(
            runtime,
            actor,
            coordinator="GAMMA" if actor == outsider else "ALPHA",
            confirmation=confirmation,
        ).refusal()
    wrong_root = runtime.home / "different-project"
    wrong_root.mkdir()
    address = "codex:other-root"
    token = (
        runtime.invoke(
            "register",
            "--as",
            address,
            "--title",
            "other root",
            "--seat",
            "BETA",
            "--project",
            wrong_root,
        )
        .success()
        .strip()
    )
    assume(
        runtime, Registration(address, token), coordinator="BETA", confirmation=confirmation
    ).refusal("repository", "project")
    extra = runtime.register("codex:competing")
    assume(runtime, confirmation=confirmation).refusal("unique", "registration")
    record_path(runtime, extra.address).unlink()
    runtime.change_registration_time(runtime.codex, earlier(2 * 3600))
    assume(runtime, confirmation=confirmation).refusal("inactive", "registration")
    assert runtime.status() == before


@pytest.mark.parametrize(
    "confirmation",
    [
        "2020-04-31T12:15:00Z",
        "2020-06-01T12:15Z",
        "2020-06-01T12:15:30.001Z",
        "2020-06-01T12:15:30+00:00",
        "2020-06-01T12:15:30Z trailing comment",
    ],
)
def test_assume_requires_a_real_canonical_timestamp(runtime, confirmation):
    stopped(runtime)
    assume(runtime, confirmation=confirmation).refusal("timestamp", "utc")
    assert runtime.status()["revision"] == 0


def test_assume_refuses_future_confirmation_empty_or_non_utf8_body_and_invalid_roster(runtime):
    confirmation = stopped(runtime)
    future = canonical(datetime.now(timezone.utc) + timedelta(days=2))
    assume(runtime, confirmation=future).refusal("future")
    assume(runtime, confirmation=confirmation, body=runtime.file("empty", b" \n")).refusal(
        "body", "empty"
    )
    assume(runtime, confirmation=confirmation, body=runtime.file("invalid", b"\xff")).refusal(
        "utf-8", "decode", "body"
    )
    original_roster = runtime.roster.read_bytes()
    runtime.roster.write_bytes(original_roster + original_roster.splitlines(keepends=True)[0])
    assume(runtime, confirmation=confirmation).refusal("roster", "duplicate")
    assert runtime.seat.read_text() == INITIAL_SEAT
    assert not tuple(runtime.handover.iterdir())


def test_assume_cannot_bypass_normal_takeover_from_ready(runtime):
    runtime.complete_release()
    confirmation = stopped(runtime)
    before = runtime.status()
    assume(runtime, confirmation=confirmation).refusal("ready", "take-over", "phase")
    assert runtime.status() == before


def test_assume_refuses_a_pending_cooperative_transaction(runtime):
    confirmation = stopped(runtime)
    crashed = runtime.release(crash="after-prepare")
    assert crashed.code == CRASH_CODE
    before = runtime.status()
    assert before["pending"]
    assume(runtime, confirmation=confirmation).refusal("pending", "recover")
    assert runtime.status() == before
    runtime.recover(runtime.claude, before["pending"]).success()
    assert runtime.status()["seat"].startswith("releasing: claude -> codex")


@pytest.mark.parametrize("scope", ["acting-seat", "other-seat", "seatless", "test-only"])
def test_any_outgoing_registration_activity_after_confirmation_refuses_assume(runtime, scope):
    confirmation = stopped(runtime)
    if scope == "acting-seat":
        runtime.invoke("watch", "--minutes", "0", actor=runtime.claude).success()
    elif scope == "seatless":
        runtime.invoke(
            "register",
            "--as",
            "claude:seatless",
            "--title",
            "seatless",
            "--project",
            runtime.repo,
        ).success()
    else:
        runtime.register("claude:other", "BETA", test_only=scope == "test-only")
    assume(runtime, confirmation=confirmation).refusal(
        "confirmation", "scan", "register", "activity"
    )
    assert runtime.status()["revision"] == 0
    assert runtime.seat.read_text() == INITIAL_SEAT


def test_only_explicitly_named_outgoing_watchers_are_tolerated(runtime):
    beta = runtime.register("claude:beta", "BETA")
    backdate(runtime, runtime.claude, earlier(120))
    confirmation = stopped(runtime, beta)
    activity = activity_path(runtime, runtime.claude)
    original_activity = activity.read_bytes()
    for watcher in (runtime.claude, beta):
        registry = record_path(runtime, watcher.address)
        old_registry = registry.read_bytes()
        runtime.invoke("watch", "--minutes", "0", actor=watcher).success()
        assert registry.read_bytes() != old_registry
    assert activity.read_bytes() == original_activity

    before = runtime.status()
    refusal = assume(runtime, confirmation=confirmation)
    refusal.refusal(runtime.claude.address)
    assert beta.address in refusal.err + refusal.out
    refusal = assume(runtime, confirmation=confirmation, stopped_sessions=[runtime.claude.address])
    refusal.refusal(beta.address)
    for item in (runtime.claude, beta):
        if item.token in refusal.err + refusal.out:
            pytest.fail("Refusal exposed an outgoing registration token", pytrace=False)
    assert runtime.status() == before

    result = json.loads(
        assume(
            runtime,
            confirmation=confirmation,
            stopped_sessions=[beta.address, runtime.claude.address],
        ).success()
    )
    assert result["revision"] == before["revision"] + 1
    assert result["switch"] == 1
    watching = sorted([runtime.claude.address, beta.address])
    assert sorted(result["watching_outgoing"]) == watching
    assert sorted(runtime.status()["watching_outgoing"]) == watching


@pytest.mark.parametrize("option", ["wrong-agent", "alias", "unregistered", "duplicate"])
def test_assume_rejects_invalid_stopped_session_flags(runtime, option):
    confirmation = stopped(runtime)
    names = {
        "wrong-agent": [runtime.codex.address],
        "alias": ["claude.ALPHA"],
        "unregistered": ["claude:missing"],
        "duplicate": [runtime.claude.address, runtime.claude.address],
    }
    before = runtime.status()
    assume(runtime, confirmation=confirmation, stopped_sessions=names[option]).refusal()
    assert runtime.status() == before


def open_thread(runtime, actor, target):
    thread = (
        runtime.invoke(
            "open",
            "--to",
            target,
            "--topic",
            "observed-write",
            "--body-file",
            runtime.body,
            actor=actor,
        )
        .success()
        .strip()
    )
    (request,) = (runtime.home / "messages" / thread).glob("*.md")
    return thread, request.name


@pytest.mark.parametrize(
    "operation",
    [
        "open",
        "claim",
        "clean",
        "refresh",
        "new-registration",
        "send",
        "ack",
        "close",
        "release-claim",
        "seat-release",
    ],
)
def test_outgoing_non_watch_activity_cannot_be_overridden(runtime, operation):
    outgoing = runtime.claude
    if operation in {"send", "ack", "claim"}:
        target = "claude" if operation == "claim" else outgoing.address
        thread, request = open_thread(runtime, runtime.codex, target)
    elif operation in {"close", "release-claim"}:
        target = "codex" if operation == "release-claim" else runtime.codex.address
        thread, request = open_thread(runtime, outgoing, target)
        if operation == "release-claim":
            runtime.invoke("claim", thread, actor=runtime.codex).success()

    confirmation = stopped(runtime)
    marker = activity_path(runtime, outgoing)
    aged_marker = marker.read_bytes()
    if operation == "new-registration":
        outgoing = runtime.register("claude:returned", "BETA")
    elif operation == "refresh":
        runtime.invoke("register", actor=outgoing).success()
    elif operation == "clean":
        runtime.invoke("clean", actor=outgoing).success()
    elif operation == "open":
        open_thread(runtime, outgoing, runtime.codex.address)
    elif operation == "claim":
        runtime.invoke("claim", thread, actor=outgoing).success()
    elif operation == "send":
        runtime.invoke(
            "send",
            thread,
            "--re",
            request,
            "--type",
            "answer",
            "--body-file",
            runtime.body,
            actor=outgoing,
        ).success()
    elif operation == "ack":
        runtime.invoke("ack", thread, "--re", request, "--text", "Review", actor=outgoing).success()
    elif operation == "close":
        runtime.invoke("close", thread, "--body-file", runtime.body, actor=outgoing).success()
    elif operation == "release-claim":
        runtime.invoke(
            "release-claim",
            thread,
            "--expect",
            runtime.codex.token,
            "--operator-confirmed",
            actor=outgoing,
        ).success()
    else:
        runtime.release().success()
    assert marker.read_bytes() != aged_marker

    before = runtime.status()
    # These writes may leave registration timestamps unchanged. The separate
    # activity marker must block assume with or without an exception flag.
    assume(runtime, confirmation=confirmation).refusal(outgoing.address)
    runtime.invoke("watch", "--minutes", "0", actor=outgoing).success()
    refusal = assume(runtime, confirmation=confirmation, stopped_sessions=[outgoing.address])
    refusal.refusal(outgoing.address)
    if outgoing.token in refusal.err + refusal.out:
        pytest.fail("Refusal exposed an outgoing registration token", pytrace=False)
    assert runtime.status() == before


def test_malformed_activity_marker_keeps_who_and_status_readable(runtime):
    confirmation = stopped(runtime)
    marker = activity_path(runtime, runtime.claude)
    contents = json.loads(marker.read_bytes())
    contents["address"] = runtime.codex.address
    damaged = json.dumps(contents).encode()
    marker.write_bytes(damaged)

    who = runtime.who(runtime.claude).lower()
    assert "activity" in who and "claude" in who and "read-only" in who
    status = runtime.status()
    diagnostic = status["diagnostic"].lower()
    assert "activity" in diagnostic and "claude" in diagnostic
    assert status["revision"] == 0
    assert status["seat"] == INITIAL_SEAT.strip()
    assert status["pending"] is None

    runtime.invoke(
        "open",
        "--to",
        runtime.codex.address,
        "--topic",
        "must-refuse",
        "--body-file",
        runtime.body,
        actor=runtime.claude,
    ).refusal("activity")
    assume(runtime, confirmation=confirmation).refusal("activity")
    assert marker.read_bytes() == damaged
    inbox = runtime.home / "messages"
    assert not inbox.exists() or not list(inbox.iterdir())
    assert not list(runtime.handover.iterdir())
    assert runtime.status() == status


def test_older_watcher_cannot_use_the_post_confirmation_exception(runtime):
    confirmation = stopped(runtime)
    outgoing = runtime.claude
    registry = record_path(runtime, outgoing.address)
    original = registry.read_text()
    registry.write_text(original.replace("macp: 1.3\n", "macp: 1.2\n"))
    runtime.invoke("watch", "--minutes", "0", actor=outgoing).success()
    assert "macp: 1.2\n" in registry.read_text()
    assume(runtime, confirmation=confirmation, stopped_sessions=[outgoing.address]).refusal(
        outgoing.address
    )
    assert runtime.status()["revision"] == 0


@pytest.mark.parametrize("damage", ["missing", "malformed"])
def test_watch_exception_requires_valid_retained_activity_evidence(runtime, damage):
    confirmation = stopped(runtime)
    outgoing = runtime.claude
    marker = activity_path(runtime, outgoing)
    if damage == "missing":
        marker.unlink()
    else:
        marker.write_bytes(b"An invalid agent activity record.\n")
    runtime.invoke("watch", "--minutes", "0", actor=outgoing).success()
    assert marker.exists() == (damage == "malformed")
    assume(runtime, confirmation=confirmation, stopped_sessions=[outgoing.address]).refusal()
    assert runtime.status()["revision"] == 0


def test_outgoing_start_after_confirmation_refuses_even_with_aged_marker(runtime):
    confirmation = stopped(runtime)
    returned = runtime.register("claude:returned", "BETA")
    marker = activity_path(runtime, returned)
    evidence = json.loads(marker.read_bytes())
    evidence["at"] = earlier(120)
    marker.write_text(json.dumps(evidence) + "\n")
    assume(runtime, confirmation=confirmation, stopped_sessions=[returned.address]).refusal(
        returned.address
    )
    assert runtime.status()["revision"] == 0


def test_watcher_cannot_change_prepared_assume_authorization(runtime):
    confirmation = stopped(runtime)
    outgoing = runtime.claude
    runtime.invoke("watch", "--minutes", "0", actor=outgoing).success()
    crashed = assume(
        runtime,
        confirmation=confirmation,
        stopped_sessions=[outgoing.address],
        crash="after-prepare",
    )
    assert crashed.code == CRASH_CODE, (crashed.out, crashed.err)
    pending = runtime.status()["pending"]
    assert pending
    runtime.invoke("watch", "--minutes", "0", actor=outgoing).success()
    assert runtime.status()["pending"] == pending
    runtime.recover(runtime.codex, pending).success()
    after = runtime.status()
    assert after["watching_outgoing"] == [outgoing.address]
    assert after["seat"].startswith("owner: codex · switch 1")
    assert after["revision"] == 1


@pytest.mark.parametrize("field", ["started", "last-scan"])
def test_assume_checks_started_and_last_scan_independently(runtime, field):
    confirmation = stopped(runtime)
    path = record_path(runtime, runtime.claude.address)
    newer = canonical(datetime.now(timezone.utc))
    data = path.read_text()
    path.write_text(
        "\n".join(
            f"{field}: {newer}" if line.startswith(field + ":") else line
            for line in data.splitlines()
        )
        + "\n"
    )
    assume(runtime, confirmation=confirmation).refusal(
        "confirmation", "scan", "register", "activity"
    )


@pytest.mark.parametrize(
    "damaged_field",
    ["started", "last-scan", "token", "header", "symlink", "invalid-version", "future-version"],
)
def test_malformed_outgoing_registry_evidence_fails_closed(runtime, damaged_field):
    confirmation = stopped(runtime)
    path = record_path(runtime, runtime.claude.address)
    if damaged_field == "symlink":
        saved = runtime.file("outside-registration", path.read_bytes())
        path.unlink()
        path.symlink_to(saved)
    elif damaged_field == "header":
        path.write_text("Not a valid registration header\n")
    elif damaged_field.endswith("-version"):
        version = "99.1" if damaged_field == "future-version" else "unparseable"
        path.write_text(path.read_text().replace("macp: 1.3\n", f"macp: {version}\n"))
    else:
        lines = path.read_text().splitlines()
        path.write_text(
            "\n".join(line for line in lines if not line.startswith(damaged_field + ":")) + "\n"
        )
    assume(runtime, confirmation=confirmation).refusal()
    assert runtime.seat.read_text() == INITIAL_SEAT
    assert not tuple(runtime.handover.iterdir())


def test_assumed_then_cooperative_switch_preserves_unread_carry_and_receives_both(runtime):
    confirmation = stopped(runtime)
    body = runtime.file("unread.md", CARRIED)
    assume(runtime, confirmation=confirmation, body=body).success()
    beta = runtime.handover / "BETA.md"
    original = beta.read_bytes().partition(b"\n")[2]
    assert original == CARRIED
    runtime.receive(runtime.codex, "ALPHA", 1).success()

    runtime.invoke("watch", "--minutes", "0", actor=runtime.claude).success()
    former_owner = runtime.who(runtime.claude)
    assert "codex" in former_owner and "read-only" in former_owner.lower()
    runtime.release(runtime.claude, target="codex").refusal()
    runtime.write(runtime.claude, "BETA", 1).refusal()
    assert beta.read_bytes().partition(b"\n")[2] == original

    runtime.complete_release(runtime.codex, "claude", number=2)
    marker = b"## Unread from switch 1 (claude -> codex)\n"
    assert beta.read_bytes().partition(marker)[2] == original
    runtime.takeover(runtime.claude, 2).success()
    runtime.receive(runtime.claude, "ALPHA", 2).success()
    assert runtime.receipt(1, "ALPHA").exists()
    assert runtime.receipt(2, "ALPHA").exists()
    assert runtime.status()["seat"].startswith("owner: claude · switch 2")


def test_cooperative_then_assume_preserves_unread_bytes_and_inherited_proofs(runtime):
    record = "MACP switch 1 · BETA\nThe first release had a filing obligation.\n".encode()
    plan = plan_for(record, seat="BETA")
    planned = runtime.json_file("filing-plan.json", [plan])
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.write(
        runtime.claude,
        "BETA",
        1,
        "--inactive-confirmed-at",
        earlier(),
        "--operator-confirmed",
        "--filing-plan",
        planned,
        body=runtime.carried,
    ).success()
    runtime.ready(runtime.claude, 1).success()
    runtime.takeover(runtime.codex, 1).success()
    runtime.receive(runtime.codex, "ALPHA", 1).success()
    beta = runtime.handover / "BETA.md"
    unread = beta.read_bytes()
    confirmation = stopped(runtime, runtime.codex)
    assume(runtime, runtime.claude, confirmation=confirmation).success()
    assert inspect_manifest(runtime, 2)["kind"] == "assumed"
    body = assert_header(runtime, 2, "BETA", "codex -> claude", confirmation)
    marker = b"## Unread from switch 1 (claude -> codex)\n"
    assert body.partition(marker)[2] == unread.partition(b"\n")[2]
    assert (runtime.home / "switches" / "2" / "baseline" / "BETA.md").read_bytes() == unread
    runtime.receive(runtime.claude, "ALPHA", 2).success()
    receiver = runtime.register("claude:beta", "BETA")
    runtime.receive(receiver, "BETA", 2).refusal("receipt", "filing")
    (runtime.repo / "result.md").write_bytes(record)
    proof = runtime.json_file(
        "receipt.json", receipt_payload(runtime, 2, "BETA", [proof_for(plan)])
    )
    runtime.receive(receiver, "BETA", 2, "--receipt-file", proof).success()
    assert runtime.receipt(2, "BETA").exists() and not beta.exists()


def test_assume_respects_high_water_from_aborted_cooperative_switch(runtime):
    runtime.release().success()
    runtime.abort(runtime.claude, 1).success()
    before = runtime.status()
    assert before["switch"] == 0
    assume(runtime, confirmation=stopped(runtime)).success()
    final = runtime.status()
    assert final["switch"] == 2
    assert final["revision"] == before["revision"] + 1
    assert inspect_manifest(runtime, 2)["kind"] == "assumed"


def partially_released(runtime, *, plan=None):
    original_beta = runtime.legacy_handover()
    runtime.release().success()
    options = ("--filing-plan", plan) if plan is not None else ()
    runtime.write(runtime.claude, "ALPHA", 1, *options, body=runtime.carried).success()
    alpha = (runtime.handover / "ALPHA.md").read_bytes()
    return original_beta, alpha


def test_assume_supersedes_abandoned_release_preserving_evidence_and_filing(runtime):
    filing = "MACP switch 1 · ALPHA\nPreserved from the abandoned release.\n".encode()
    plan = plan_for(filing)
    planned = runtime.json_file("filing-plan.json", [plan])
    old_beta, old_alpha = partially_released(runtime, plan=planned)
    source = runtime.home / "switches" / "1"
    original_records = {path: path.read_bytes() for path in source.rglob("*") if path.is_file()}
    before = runtime.status()
    confirmation = stopped(runtime)
    observed = b"The incoming coordinator retained the reported work.\r\n"
    body = runtime.file("superseding-observation.md", observed)
    result = json.loads(assume(runtime, confirmation=confirmation, body=body).success())
    assert result["switch"] == 2
    assert result["revision"] == before["revision"] + 1
    assert result["seat"].startswith("owner: codex · switch 2")
    assert result["pending"] is None
    assert inspect_manifest(runtime, 2)["supersedes"] == 1
    assert all(path.read_bytes() == original for path, original in original_records.items())

    archive = runtime.home / "archive" / "switch-1-abort-1"
    assert (archive / "seat").read_text().strip() == before["seat"]
    assert (archive / "roster").read_bytes() == runtime.roster.read_bytes()
    assert (archive / "handover" / "ALPHA.md").read_bytes() == old_alpha
    assert (archive / "handover" / "BETA.md").read_bytes() == old_beta
    assert (archive / "reason.txt").read_bytes().strip()
    assert json.loads((archive / "manifest.json").read_bytes())["superseded_by"] == 2

    for seat, number, direction, old in (
        ("ALPHA", 1, "claude -> codex", old_alpha),
        ("BETA", 0, "codex -> claude", old_beta),
    ):
        content = assert_header(runtime, 2, seat, "claude -> codex", confirmation)
        section = f"## Unread from switch {number} ({direction})\n".encode()
        assert content.startswith(observed)
        assert content.partition(section)[2] == old.partition(b"\n")[2]
        path = runtime.home / "switches" / "2" / "baseline" / f"{seat}.md"
        assert path.read_bytes() == old

    runtime.receive(runtime.codex, "ALPHA", 1).refusal("switch")
    runtime.receive(runtime.codex, "ALPHA", 2).refusal("receipt", "filing")
    (runtime.repo / "result.md").write_bytes(filing)
    proof = runtime.json_file("proof.json", receipt_payload(runtime, 2, "ALPHA", [proof_for(plan)]))
    runtime.receive(runtime.codex, "ALPHA", 2, "--receipt-file", proof).success()
    assert runtime.receipt(2, "ALPHA").is_file()


@pytest.mark.parametrize("drift", ["release-bytes", "release-record", "unread", "roster"])
def test_assume_refuses_damaged_cooperative_release_evidence(runtime, drift):
    partially_released(runtime)
    confirmation = stopped(runtime)
    paths = {
        "release-bytes": runtime.handover / "ALPHA.md",
        "release-record": runtime.home / "switches" / "1" / "releases" / "ALPHA.json",
        "unread": runtime.handover / "BETA.md",
        "roster": runtime.roster,
    }
    changed = paths[drift]
    damaged = changed.read_bytes() + b"\nReplacement evidence\n"
    changed.write_bytes(damaged)
    before = runtime.status()
    outcome = assume(runtime, confirmation=confirmation)
    outcome.refusal()
    assert changed.read_bytes() == damaged
    assert runtime.status() == before
    assert not (runtime.home / "switches" / "2").exists()
    assert not (runtime.home / "archive").exists()


def test_assume_requires_releasing_line_addressed_to_current_caller(runtime):
    partially_released(runtime)
    before = runtime.status()
    assume(runtime, runtime.claude, confirmation=stopped(runtime, runtime.codex)).refusal(
        "incoming", "addressed", "owner", "releasing"
    )
    assert runtime.status() == before


def test_assume_watch_exception_cannot_validate_an_older_invalidated_release(runtime):
    runtime.release().success()
    beta = runtime.register("claude:beta", "BETA")
    backdate(runtime, beta, earlier(120))
    runtime.release_confirmed_inactive(runtime.claude, 1, confirmation=earlier(60)).success()
    confirmation = stopped(runtime)
    runtime.invoke("watch", "--minutes", "0", actor=beta).success()
    before = runtime.status()
    assume(runtime, confirmation=confirmation, stopped_sessions=[beta.address]).refusal(
        "inactive", "scan", "confirmation"
    )
    assert runtime.status() == before
    assert not (runtime.home / "switches" / "2").exists()


@pytest.mark.parametrize(
    "point",
    [
        "after-prepare",
        "after-write:archive/switch-1-abort-1",
        "after-write:seat",
        "after-write:switches/control.json",
    ],
)
def test_abandoned_release_recovery_installs_one_archive_and_one_owner(runtime, point):
    beta, alpha = partially_released(runtime)
    confirmation = stopped(runtime)
    before = runtime.status()
    crashed = assume(runtime, confirmation=confirmation, crash=point)
    assert crashed.code == CRASH_CODE, (point, crashed.out, crashed.err)
    pending = runtime.status()["pending"]
    assert pending
    archive = runtime.home / "archive" / "switch-1-abort-1"
    if point == "after-prepare":
        assert not archive.exists()
        assert not (runtime.home / "switches" / "2").exists()
    else:
        archived = {path: path.read_bytes() for path in archive.rglob("*") if path.is_file()}
        assert archived[archive / "handover" / "ALPHA.md"] == alpha
        assert archived[archive / "handover" / "BETA.md"] == beta
    runtime.recover(runtime.claude, pending).refusal("agent", "seat", "role")
    runtime.recover(runtime.codex, pending).success()
    assert list(archive.parent.glob("switch-1-abort-*")) == [archive]
    assert (archive / "handover" / "ALPHA.md").read_bytes() == alpha
    assert (archive / "handover" / "BETA.md").read_bytes() == beta
    if point != "after-prepare":
        assert all(path.read_bytes() == data for path, data in archived.items())
    final = runtime.status()
    assert final["pending"] is None
    assert final["revision"] == before["revision"] + 1
    assert final["switch"] == 2
    assert final["seat"].startswith("owner: codex · switch 2")


def test_incomplete_superseded_archive_blocks_recovery_before_owner_publication(runtime):
    partially_released(runtime)
    confirmation = stopped(runtime)
    archive_point = "after-write:archive/switch-1-abort-1"
    crashed = assume(runtime, confirmation=confirmation, crash=archive_point)
    assert crashed.code == CRASH_CODE, (crashed.out, crashed.err)
    before = runtime.status()
    assert before["pending"]
    archived = runtime.home / "archive" / "switch-1-abort-1" / "handover" / "ALPHA.md"
    original = archived.read_bytes()
    archived.unlink()
    runtime.recover(runtime.codex, before["pending"]).refusal("archive")
    assert runtime.status() == before
    assert not archived.exists()
    assert not (runtime.home / "switches" / "2").exists()
    archived.write_bytes(original)
    runtime.recover(runtime.codex, before["pending"]).success()
    assert runtime.status()["seat"].startswith("owner: codex · switch 2")


@pytest.mark.parametrize(
    "record",
    ["manifest.json", "releases/ALPHA.json", "baseline/BETA.md"],
)
def test_superseding_recovery_refuses_drift_in_frozen_release_evidence(runtime, record):
    partially_released(runtime)
    stopped_at = stopped(runtime)
    result = assume(runtime, confirmation=stopped_at, crash="after-prepare")
    assert result.code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    evidence = runtime.home / "switches" / "1" / record
    original = evidence.read_bytes()
    evidence.write_bytes(b"Unexpected evidence replacement.\n")
    runtime.recover(runtime.codex, pending).refusal("third file state")
    assert runtime.status()["pending"] == pending
    assert not (runtime.home / "archive").exists()
    evidence.write_bytes(original)
    runtime.recover(runtime.codex, pending).success()
    assert runtime.status()["seat"].startswith("owner: codex · switch 2")


def test_assume_and_cooperative_release_race_can_commit_only_one_mutation(runtime):
    confirmation = stopped(runtime)
    original = runtime.status()
    barrier = Barrier(2)

    def compete(command):
        barrier.wait(timeout=5)
        return command()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            compete,
            lambda: assume(runtime, confirmation=confirmation, revision=original["revision"]),
        )
        second = executor.submit(compete, lambda: runtime.release(revision=original["revision"]))
        results = [first.result(timeout=20), second.result(timeout=20)]
    assert sum(item.code == 0 for item in results) == 1
    after = runtime.status()
    assert after["revision"] == original["revision"] + 1
    assert after["switch"] == 1 and after["pending"] is None
    expected = "owner: codex" if results[0].code == 0 else "releasing: claude -> codex"
    assert after["seat"].startswith(expected)


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:switches/1/roster",
        "after-write:switches/1/manifest.json",
        "after-write:switches/1/baseline/BETA.md",
        "after-write:handover/ALPHA.md",
        "after-write:switches/1/releases/ALPHA.json",
        "after-write:handover/BETA.md",
        "after-write:switches/1/releases/BETA.json",
        "after-write:seat",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_assume_crash_at_each_durable_boundary_recovers_one_switch(runtime, point):
    original_beta = runtime.legacy_handover()
    confirmation = stopped(runtime)
    before = runtime.status()
    crashed = assume(runtime, confirmation=confirmation, crash=point)
    assert crashed.code == CRASH_CODE, (point, crashed.out, crashed.err)
    after_failure = runtime.status()
    if point == "before-prepare":
        assert after_failure == before
        assert (runtime.handover / "BETA.md").read_bytes() == original_beta
        assume(runtime, confirmation=confirmation).success()
    elif point == "after-clear":
        assert after_failure["pending"] is None
        assume(runtime, confirmation=confirmation, revision=before["revision"])
    else:
        pending = after_failure["pending"]
        assert pending
        assert "read-only" in runtime.who(runtime.claude).lower()
        assert "read-only" in runtime.who(runtime.codex).lower()
        recovered = json.loads(runtime.recover(runtime.codex, pending).success())
        assert recovered["recovery"] == "committed"
    final = runtime.status()
    assert final["revision"] == before["revision"] + 1
    assert final["switch"] == 1
    assert final["seat"].startswith("owner: codex · switch 1")
    assert final["releases"] == {"ALPHA": "released", "BETA": "released"}
    assert final["pending"] is None
    assert inspect_manifest(runtime, 1)["kind"] == "assumed"
    carried = assert_header(runtime, 1, "BETA", "claude -> codex", confirmation)
    marker = b"## Unread from switch 0 (codex -> claude)\n"
    assert carried.partition(marker)[2] == original_beta.partition(b"\n")[2]
    assert sorted(
        path.name for path in (runtime.home / "switches").iterdir() if path.name.isdecimal()
    ) == ["1"]


@pytest.mark.parametrize("drift", ["roster", "unexpected-seat", "unexpected-handover"])
def test_assume_recovery_refuses_third_values_and_roster_drift(runtime, drift):
    runtime.legacy_handover()
    confirmation = stopped(runtime)
    crashed = assume(runtime, confirmation=confirmation, crash="after-prepare")
    assert crashed.code == CRASH_CODE
    before = runtime.status()
    assert before["pending"]
    if drift == "roster":
        changed = runtime.roster
        value = changed.read_bytes() + b"# Changed after authorization\n"
    elif drift == "unexpected-seat":
        changed = runtime.seat
        value = changed.read_bytes().replace(b"switch 0", b"switch 7")
    else:
        changed = runtime.handover / "BETA.md"
        value = changed.read_bytes() + b"Unexpected replacement\n"
    original = changed.read_bytes()
    changed.write_bytes(value)
    runtime.recover(runtime.codex, before["pending"]).refusal("roster", "third", "unexpected")
    assert changed.read_bytes() == value
    interrupted = runtime.status()
    assert interrupted["pending"] == before["pending"]
    assert interrupted["revision"] == before["revision"]
    assert "read-only" in runtime.who().lower()
    assert not (runtime.handover / "ALPHA.md").exists()
    changed.write_bytes(original)
    runtime.recover(runtime.codex, before["pending"]).success()
    assert runtime.status()["pending"] is None
    assert runtime.status()["seat"].startswith("owner: codex")


@pytest.mark.parametrize(
    "point", ["after-prepare", "after-write:seat", "after-write:switches/control.json"]
)
def test_postprepare_outgoing_activity_cannot_veto_or_recover_as_former_owner(runtime, point):
    confirmation = stopped(runtime)
    before = runtime.status()
    crashed = assume(runtime, confirmation=confirmation, crash=point)
    assert crashed.code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    runtime.invoke("watch", "--minutes", "0", actor=runtime.claude).success()
    runtime.register("claude:returned", "BETA", test_only=True)
    assert runtime.status()["pending"] == pending
    assert "read-only" in runtime.who(runtime.claude).lower()
    runtime.recover(runtime.claude, pending).refusal("agent", "seat", "role")
    runtime.release(runtime.claude, target="codex").refusal("pending", "recover")
    recovered = json.loads(runtime.recover(runtime.codex, pending).success())
    assert recovered["recovery"] == "committed"
    final = runtime.status()
    assert final["seat"].startswith("owner: codex · switch 1")
    assert final["revision"] == before["revision"] + 1
    assert final["pending"] is None
    assert "read-only" in runtime.who(runtime.claude).lower()
    assert_header(runtime, 1, "BETA", "claude -> codex", confirmation)


def test_assume_manifest_and_journal_do_not_store_live_tokens(runtime):
    confirmation = stopped(runtime)
    crashed = assume(runtime, confirmation=confirmation, crash="after-prepare")
    assert crashed.code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    journal = (runtime.home / "switches" / "pending" / "manifest.json").read_bytes()
    for registration in (runtime.claude, runtime.codex):
        if registration.token.encode() in journal:
            pytest.fail("Plaintext registration token in pending assume", pytrace=False)
    runtime.recover(runtime.codex, pending).success()
    stored = runtime.home / "switches" / "1"
    for path in stored.rglob("*"):
        if path.is_file():
            record = path.read_bytes()
            for registration in (runtime.claude, runtime.codex):
                if registration.token.encode() in record:
                    pytest.fail("Plaintext registration token in committed assume", pytrace=False)
