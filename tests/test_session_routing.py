"""Stable session addresses, title observations and idle delivery through the CLI."""

import json

import pytest
from test_projects import Session
from test_projects import runtime as runtime

HOST_ID = "6f0e1b85-3857-4baf-8ec2-d5c991571c84"


def fake_codex(runtime):
    index = runtime.directory / "codex-index"
    index.mkdir()
    return index / "session_index.jsonl", {"CODEX_HOME": str(index), "CODEX_THREAD_ID": HOST_ID}


def title_record(title, *, at="2030-02-10T09:00:00Z"):
    return json.dumps({"id": HOST_ID, "thread_name": title, "updated_at": at}) + "\n"


def register_host(runtime, env):
    identity = runtime.call("register", "--as", "codex", "--detect-host", "--json", env=env).data()
    session = Session(identity["address"], identity["token"])
    runtime.tokens.add(session.token)
    return session


def open_title(runtime, title, env, topic):
    return runtime.call(
        "open",
        "--global",
        "--to-title",
        title,
        "--to-agent",
        "codex",
        "--topic",
        topic,
        "--body-file",
        runtime.body,
        "--json",
        actor=runtime.claude,
        env=env,
    )


def test_title_refresh_resolves_the_current_title_without_reregistering(runtime):
    index, env = fake_codex(runtime)
    index.write_text(title_record("Old Label"))
    receiver = register_host(runtime, env)
    project = runtime.init("scoped-claim")
    runtime.claim(project, receiver).success()
    original = json.loads(runtime.record_path(receiver).read_text())
    claims = runtime.status(project)["claims"]
    thread, message = runtime.open(runtime.claude, receiver.address, "--global")

    with index.open("a") as handle:
        handle.write(title_record("Maße Review", at="2030-02-10T09:00:10Z"))
    current = open_title(runtime, "MASSE Review", env, "resolved-title").data()
    assert current["address"] == receiver.address and current["state"] == "live"
    assert receiver.address in current["thread"]
    original_text = (runtime.home / "messages" / thread / message).read_text()
    assert f"To: {receiver.address}\n" in original_text
    assert "To-Title: Old Label\n" in original_text
    assert "Maße Review" not in original_text
    (new_open,) = (runtime.home / "messages" / current["thread"]).glob("*.md")
    assert "To-Title: Maße Review\n" in new_open.read_text()
    assert HOST_ID not in new_open.read_text()
    open_title(runtime, "Old Label", env, "old-name").refusal("no", "unknown")

    new_record = json.loads(runtime.record_path(receiver).read_text())
    for field in ("address", "generation", "started", "last-scan", "liveness"):
        assert new_record[field] == original[field]
    assert runtime.status(project)["claims"] == claims
    runtime.call("ack", thread, "--re", message, "--text", "I have it", actor=receiver).success()


def test_duplicate_title_resolves_only_by_explicit_id(runtime):
    first = runtime.register("codex:duplicate")
    second = runtime.register("codex:duplicate")
    assert first.address != second.address
    requested = open_title(runtime, "DuPlIcAtE", {}, "ambiguous")
    requested.refusal("ambiguous", "multiple")
    assert first.address in requested.err and second.address in requested.err

    thread, message = runtime.open(runtime.claude, second.address, "--global")
    _, excluded = runtime.watch(first, "--minutes", 0)
    _, included = runtime.watch(second, "--minutes", 0)
    assert all(item.get("thread") != thread for item in excluded)
    assert any(item["event"] == "request" and item["message"] == message for item in included)


def test_idle_reservation_receives_mail_then_resumes_by_exact_id(runtime):
    index, env = fake_codex(runtime)
    index.write_text(title_record("Idle Chat"))
    receiver = register_host(runtime, env)
    project = runtime.init("held")
    runtime.claim(project, receiver).success()
    runtime.age_registration(receiver)
    assert not runtime.status(project)["claims"]

    opened = open_title(runtime, "Idle Chat", env, "mail-to-idle").data()
    assert opened["address"] == receiver.address and opened["state"] == "idle"
    assert not runtime.status(project)["claims"]
    runtime.call("register", actor=receiver).success()
    _, events = runtime.watch(receiver, "--minutes", 0)
    assert any(item["event"] == "request" and item["thread"] == opened["thread"] for item in events)
    assert not runtime.status(project)["claims"]


def test_host_metadata_alone_cannot_retrieve_live_token(runtime):
    index, env = fake_codex(runtime)
    index.write_text(title_record("Verified Chat"))
    previous = register_host(runtime, env)
    runtime.call("register", "--as", "codex", "--detect-host", "--json", env=env).refusal(
        "credential", "token", "live"
    )
    runtime.age_registration(previous)
    current = register_host(runtime, env)
    assert current.address == previous.address
    if current.token == previous.token:
        pytest.fail("A hosted return reused a retired registration credential", pytrace=False)
    runtime.call("register", actor=previous).refusal("displaced", "token", "generation")


def test_renamed_cooperative_target_keeps_the_exact_offer(runtime):
    project = runtime.init("handover-target")
    runtime.claim(project).success()
    runtime.release(project).success()
    original = runtime.status(project)
    runtime.call("register", "--title", "Renamed incoming agent", actor=runtime.codex).success()
    renamed = runtime.status(project)
    assert renamed["release"] == original["release"]
    assert renamed["release"]["to"] == runtime.codex.address
    assert runtime.take(project, "cooperative").data()["owner"] == "codex"
