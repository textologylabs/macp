"""Host-bound MACP registrations retain the same identity across a live rename."""

import json
import re

import pytest
from test_projects import (
    CRASH,
    Session,
    activity_file,
    age_writer,
    claim_addresses,
    crash_at,
    stopped_take,
    utc_before,
)
from test_projects import runtime as runtime

HOST = "scratch-desktop-session"


def register_host(runtime, address, *, host=HOST, previous=None, project=None):
    title = address.split(":", 1)[1].replace("-", " ")
    options = ("--project", project) if project is not None else ()
    token = (
        runtime.call(
            "register",
            "--as",
            address,
            "--title",
            title,
            "--host-session",
            host,
            *options,
            registration_echo=previous.token if previous is not None else None,
        )
        .success()
        .strip()
    )
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        pytest.fail("Host registration did not return a token", pytrace=False)
    runtime.tokens.add(token)
    return Session(address, token)


def assert_same_token(left, right):
    if left.token != right.token:
        pytest.fail("Live host rename changed its registration generation", pytrace=False)


def assert_distinct_tokens(left, right):
    if left.token == right.token:
        pytest.fail("Separate registrations unexpectedly share a generation", pytrace=False)


def test_host_rename_keeps_live_claim_and_does_not_record_project_activity(runtime):
    project = runtime.init("claimed-before-rename")
    old = register_host(runtime, "claude:desk", project=project)
    runtime.claim(project, old).success()
    before = runtime.status(project)
    (claim,) = before["claims"]
    marker = activity_file(runtime, project, old)
    observed = marker.read_bytes()

    current = register_host(runtime, "claude:renamed", previous=old, project=project)
    assert_same_token(old, current)
    after = runtime.status(project)
    (updated,) = after["claims"]
    assert claim_addresses(after) == {current.address}
    assert (updated["generation"], updated["liveness"]) == (
        claim["generation"],
        claim["liveness"],
    )
    assert after["revision"] == before["revision"]
    assert after["owner"] == "claude"
    assert marker.read_bytes() == observed
    runtime.mutate(project, old, "activity", "--operation", "commit").success()
    runtime.mutate(project, current, "activity", "--operation", "push").success()
    assert claim_addresses(runtime.status(project)) == {current.address}


def test_messages_route_to_both_live_names_without_replaying_a_delivered_close(runtime):
    old = register_host(runtime, "codex:desk")
    previously_closed, _ = runtime.open(runtime.claude, old.address, "--global")
    runtime.call(
        "close", previously_closed, "--body-file", runtime.body, actor=runtime.claude
    ).success()
    code, initial = runtime.watch(old, "--until-event", "--minutes", 0)
    assert code == 0 and [event["event"] for event in initial] == ["close"]

    current = register_host(runtime, "codex:renamed", previous=old)
    assert_same_token(old, current)
    code, restarted = runtime.watch(current, "--until-event", "--minutes", 0)
    assert code == 124 and [event["event"] for event in restarted] == ["timeout"]

    old_thread, old_request = runtime.open(runtime.claude, old.address, "--global")
    new_thread, new_request = runtime.open(runtime.claude, current.address, "--global")
    code, received = runtime.watch(current, "--until-event", "--minutes", 0)
    assert code == 0
    assert {event["thread"] for event in received if event["event"] == "request"} == {
        old_thread,
        new_thread,
    }
    for session, thread, message in (
        (old, old_thread, old_request),
        (current, new_thread, new_request),
    ):
        runtime.call(
            "send",
            thread,
            "--re",
            message,
            "--type",
            "answer",
            "--body-file",
            runtime.body,
            actor=session,
        ).success()
    code, replies = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 0
    assert {(event["thread"], event["type"]) for event in replies if event["event"] == "reply"} == {
        (old_thread, "answer"),
        (new_thread, "answer"),
    }


@pytest.mark.parametrize("stage", ["offered", "pending-take"])
def test_cooperative_target_rename_preserves_offer_or_pending_take(runtime, stage):
    project = runtime.init("cooperative-target-rename")
    old = register_host(runtime, "codex:desk")
    runtime.claim(project).success()
    runtime.release(project, target=old).success()
    offered = runtime.status(project)
    assert offered["release"]["status"] == "offered"
    if stage == "pending-take":
        outcome = runtime.take(project, "cooperative", old, driver=crash_at("after-prepare"))
        assert outcome.code == CRASH, (outcome.out, outcome.err)
        pending = runtime.status(project)["pending"]
        assert pending

    current = register_host(runtime, "codex:renamed", previous=old)
    assert_same_token(old, current)
    if stage == "offered":
        assert runtime.status(project)["release"]["status"] == "offered"
        runtime.take(project, "cooperative", current).success()
    else:
        assert runtime.status(project)["pending"] == pending
        runtime.recover(current, pending, project).success()
    status = runtime.status(project)
    assert status["owner"] == "codex" and status["revision"] == offered["revision"] + 1
    assert status["release"] is None and status["pending"] is None


@pytest.mark.parametrize("name", ["old", "primary", "both"])
def test_stopped_writer_name_accepts_live_alias_without_renewing_activity(runtime, name):
    project = runtime.init("stopped-before-rename")
    old = register_host(runtime, "claude:desk", project=project)
    runtime.claim(project, old).success()
    age_writer(runtime, project, old)
    cutoff = utc_before(30)
    marker = activity_file(runtime, project, old)
    observed = marker.read_bytes()

    current = register_host(runtime, "claude:renamed", previous=old, project=project)
    assert_same_token(old, current)
    assert marker.read_bytes() == observed
    assert set(marker.parent.glob("*.json")) == {marker}
    stopped_take(runtime, project, cutoff).refusal(current.address)
    names = {
        "old": [old.address],
        "primary": [current.address],
        "both": [old.address, current.address],
    }
    flags = [argument for address in names[name] for argument in ("--stopped-session", address)]
    stopped_take(runtime, project, cutoff, *flags).success()
    assert runtime.status(project)["owner"] == "codex"


@pytest.mark.parametrize("reservation", ["primary", "alias"])
def test_live_registration_blocks_a_different_host_from_taking_its_name(runtime, reservation):
    original = register_host(runtime, "claude:sender")
    other = register_host(runtime, "claude:occupied", host="another-desktop-session")
    if reservation == "alias":
        current = register_host(
            runtime, "claude:other-title", host="another-desktop-session", previous=other
        )
        assert_same_token(other, current)
    attempt = runtime.call(
        "register",
        "--as",
        other.address,
        "--title",
        "occupied",
        "--host-session",
        HOST,
    )
    attempt.refusal("name", "registered", "occupied", "live")
    for session in (original, other):
        code, events = runtime.watch(session, "--until-event", "--minutes", 0)
        assert code == 124 and [event["event"] for event in events] == ["timeout"]


def test_malformed_live_alias_cannot_be_reclaimed_or_used_to_read_mail(runtime):
    old = register_host(runtime, "codex:desk")
    private_thread, request = runtime.open(runtime.claude, old.address, "--global")
    current = register_host(runtime, "codex:renamed", previous=old)
    assert_same_token(old, current)
    path = runtime.record_path(current)
    lines = path.read_text().splitlines()
    assert sum(line.startswith("aliases:") for line in lines) == 1
    malformed = json.dumps([old.address, old.address])
    path.write_text(
        "\n".join(
            f"aliases: {malformed}" if line.startswith("aliases:") else line for line in lines
        )
        + "\n"
    )

    for flags in ((), ("--host-session", "different-desktop-session")):
        runtime.call("register", "--as", old.address, "--title", "desk", *flags).refusal(
            "alias", "registration", "name"
        )
    outsider = runtime.register("codex:independent")
    code, events = runtime.watch(
        Session(old.address, outsider.token), "--until-event", "--minutes", 0
    )
    assert code != 0 and not any(event.get("thread") == private_thread for event in events)
    runtime.call(
        "send",
        private_thread,
        "--re",
        request,
        "--type",
        "answer",
        "--body-file",
        runtime.body,
        actor=outsider,
    ).refusal("participant", "recipient", "alias", "registration")
    assert [
        message.name for message in (runtime.home / "messages" / private_thread).glob("*.md")
    ] == [request]

    allowed, _ = runtime.open(runtime.claude, outsider.address, "--global")
    code, events = runtime.watch(outsider, "--until-event", "--minutes", 0)
    assert code == 0
    assert [event["thread"] for event in events if event["event"] == "request"] == [allowed]


def test_two_live_alias_claimants_cannot_read_or_reply_to_an_ambiguous_route(runtime):
    alias = register_host(runtime, "codex:desk")
    private_thread, request = runtime.open(runtime.claude, alias.address, "--global")
    first = register_host(runtime, "codex:first-primary", previous=alias)
    second = register_host(runtime, "codex:second-primary", host="another-desktop-session")
    with runtime.record_path(second).open("a", encoding="utf-8") as record:
        record.write(f"aliases: {json.dumps([alias.address])}\n")

    for claimant in (first, second):
        distinct, _ = runtime.open(runtime.claude, claimant.address, "--global")
        code, events = runtime.watch(claimant, "--until-event", "--minutes", 0)
        assert code == 0
        assert not any(item.get("thread") == private_thread for item in events)
        assert [item["thread"] for item in events if item["event"] == "request"] == [distinct]
        runtime.call(
            "send",
            private_thread,
            "--re",
            request,
            "--type",
            "answer",
            "--body-file",
            runtime.body,
            actor=claimant,
        ).refusal("ambiguous", "alias", "participant", "recipient")

    assert [
        message.name for message in (runtime.home / "messages" / private_thread).glob("*.md")
    ] == [request]


def test_stale_alias_remains_unroutable_after_refresh_and_can_be_reused(runtime):
    old = register_host(runtime, "codex:desk")
    current = register_host(runtime, "codex:renamed", previous=old)
    assert_same_token(old, current)
    runtime.age_registration(current, instant=utc_before(25 * 3600))
    runtime.call(
        "open",
        "--to",
        runtime.claude.address,
        "--topic",
        "stale-sender",
        "--body-file",
        runtime.body,
        "--global",
        actor=old,
    ).refusal("alias", "displaced", "registration")

    runtime.call("register", actor=current).success()
    runtime.call("clean", actor=runtime.claude).success()
    runtime.call(
        "open",
        "--to",
        runtime.claude.address,
        "--topic",
        "retired-alias",
        "--body-file",
        runtime.body,
        "--global",
        actor=old,
    ).refusal("alias", "displaced", "registration")
    thread, _ = runtime.open(runtime.claude, old.address, "--global")
    code, events = runtime.watch(current, "--until-event", "--minutes", 0)
    assert code == 124 and [event["event"] for event in events] == ["timeout"]

    replacement = runtime.register(old.address)
    assert_distinct_tokens(replacement, current)
    code, events = runtime.watch(replacement, "--until-event", "--minutes", 0)
    assert code == 0 and [(event["event"], event["thread"]) for event in events] == [
        ("request", thread)
    ]


def test_stale_host_registration_gets_a_new_generation(runtime):
    old = register_host(runtime, "codex:desk")
    current = register_host(runtime, "codex:renamed", previous=old)
    runtime.age_registration(current)
    returned = register_host(runtime, "codex:returned")
    assert_distinct_tokens(returned, current)
    code, events = runtime.watch(old, "--until-event", "--minutes", 0)
    assert code == 1 and [event["event"] for event in events] == ["displaced"]
    code, events = runtime.watch(returned, "--until-event", "--minutes", 0)
    assert code == 124 and [event["event"] for event in events] == ["timeout"]


def test_unbound_and_other_agent_registrations_do_not_merge_with_a_host(runtime):
    bound = register_host(runtime, "codex:desk")
    unrelated = runtime.register("codex:separate")
    counterpart = register_host(runtime, "claude:desk")
    assert_distinct_tokens(bound, unrelated)
    assert_distinct_tokens(bound, counterpart)
    thread, _ = runtime.open(runtime.claude, unrelated.address, "--global")
    code, events = runtime.watch(bound, "--until-event", "--minutes", 0)
    assert code == 124 and [event["event"] for event in events] == ["timeout"]
    code, events = runtime.watch(unrelated, "--until-event", "--minutes", 0)
    assert code == 0 and [(event["event"], event["thread"]) for event in events] == [
        ("request", thread)
    ]


def test_codex_discovery_cli_outputs_machine_identity_and_reuses_the_live_host(runtime):
    codex_home = runtime.directory / "codex-index"
    codex_home.mkdir()
    index = codex_home / "session_index.jsonl"
    env = {"CODEX_HOME": str(codex_home), "CODEX_THREAD_ID": HOST}
    index.write_text(json.dumps({"id": HOST, "thread_name": "First title"}) + "\n")

    identity = runtime.call("register", "--as", "codex", "--detect-host", "--json", env=env).data()
    assert set(identity) == {"address", "token"}
    assert identity["address"] == "codex:first-title"
    token = identity["token"]
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        pytest.fail("Auto-registration did not return a valid token", pytrace=False)
    runtime.tokens.add(token)
    index.write_text(json.dumps({"id": HOST, "thread_name": "New title"}) + "\n")
    repeated = (
        runtime.call("register", "--as", "codex", "--detect-host", env=env, registration_echo=token)
        .success()
        .strip()
    )
    assert_same_token(Session("codex:first-title", token), Session("codex:new-title", repeated))

    listing = runtime.call("sessions").success()
    assert "New title" in listing and HOST not in listing


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        (("--as", "claude", "--detect-host"), "requires --as codex"),
        (("--as", "codex", "--host-session", " trailing ", "--title", "Desk"), "whitespace"),
        (("--as", "codex", "--host-session", HOST), "requires --title"),
        (
            ("--as", "codex:wrong", "--host-session", HOST, "--title", "Desk"),
            "does not match",
        ),
    ],
)
def test_invalid_host_registration_controls_leave_existing_sessions_unchanged(
    runtime, options, reason
):
    roster = runtime.call("sessions").success()
    runtime.call("register", *options).refusal(reason)
    assert runtime.call("sessions").success() == roster


def test_token_refresh_cannot_bind_another_host(runtime):
    path = runtime.record_path(runtime.codex)
    original = path.read_bytes()
    runtime.call("register", "--host-session", HOST, actor=runtime.codex).refusal("refresh")
    assert path.read_bytes() == original


def test_clean_retires_lapsed_aliases_without_deleting_the_registration(runtime):
    old = register_host(runtime, "codex:desk")
    current = register_host(runtime, "codex:renamed", previous=old)
    path = runtime.record_path(current)
    assert "aliases:" in path.read_text()
    runtime.age_registration(current)

    runtime.call("clean", actor=runtime.claude).success()
    assert runtime.record_path(current) == path
    assert "aliases:" not in path.read_text()
    replacement = runtime.register(old.address)
    assert_distinct_tokens(replacement, current)


def test_escaped_alias_evidence_in_damaged_metadata_keeps_its_route_reserved(runtime):
    first = register_host(runtime, "codex:desk")
    second = register_host(runtime, "codex:brief", previous=first)
    current = register_host(runtime, "codex:current", previous=second)
    path = runtime.record_path(current)
    # The alternate name is identifiable even though a preceding JSON field is invalid.
    damaged = r'aliases: ["\q", "codex:br\u0069ef"]'
    path.write_text(
        "\n".join(
            damaged if line.startswith("aliases:") else line
            for line in path.read_text().splitlines()
        )
        + "\n"
    )
    runtime.call("register", "--as", second.address, "--title", "brief").refusal("alias")
    separate = runtime.register("codex:brief-independent")
    assert_distinct_tokens(separate, current)


def test_legacy_bare_auth_cannot_open_a_thread_to_its_own_live_alias(runtime):
    old = register_host(runtime, "codex:desk")
    current = register_host(runtime, "codex:renamed", previous=old)
    bare = Session("codex", current.token)
    runtime.call(
        "open",
        "--to",
        old.address,
        "--topic",
        "self-alias",
        "--body-file",
        runtime.body,
        "--global",
        actor=bare,
    ).refusal("itself")
    assert not (runtime.home / "messages").exists()
    thread, _ = runtime.open(bare, runtime.claude.address, "--global")
    assert f"__{current.address}__" in thread
