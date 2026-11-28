"""Operator thread summaries and optional human watch output use the existing mailbox."""

import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from mailbox_runtime import Session
from mailbox_runtime import runtime as runtime

from macp import cli


def files_in(home):
    return {
        path.relative_to(home): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in home.rglob("*")
    }


def only_row(runtime, *options):
    (row,) = runtime.call("threads", "--json", *options).data()
    return row


def test_empty_overview_leaves_an_uninitialized_home_absent(runtime):
    home = runtime.directory / "unused"
    assert runtime.call("threads", "--json", env={"MACP_HOME": str(home)}).data() == []
    assert not home.exists()


def test_listing_resolves_renames_without_reading_bodies_or_rewriting_mail(runtime):
    native_id = "a8eae07b-f14c-4c5b-86fb-02cd2b67df30"
    issued = runtime.call(
        "register",
        "--as",
        "codex",
        "--detect-host",
        "--title",
        "Old Name",
        "--json",
        env={"CODEX_THREAD_ID": native_id, "CODEX_HOME": str(runtime.directory)},
    ).data()
    sender = Session(issued["address"], issued["token"])
    runtime.tokens.add(sender.token)
    slot = sender.address.replace(":", "-", 1) + ".json"
    reservation = json.loads((runtime.home / "routing" / "ids" / slot).read_text())
    assert reservation["binding"]["host_id"] == native_id
    receiver = runtime.register("claude:Peer-Review")
    thread, opening = runtime.open(sender, receiver.address)
    path = runtime.home / "messages" / thread / opening
    header, _, _ = path.read_bytes().partition(b"\n\n")
    # A header-only overview still works when the message body cannot be decoded.
    data = header + b"\n\nprivate body sentinel \xff\nFrom-Title: forged body label\n"
    path.write_bytes(data)
    runtime.call("register", "--title", "Renamed Builder", actor=sender).success()
    original = files_in(runtime.home)
    row = only_row(runtime)
    assert row["thread"] == thread and row["topic"] == "scratch-review"
    assert (row["from"], row["from_title"]) == (sender.address, "Renamed Builder")
    assert (row["to"], row["to_title"]) == (receiver.address, "Peer Review")
    assert row["state"] == "awaiting-ack" and row["last_type"] == "request"
    opened = datetime.strptime(thread[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    assert datetime.fromisoformat(row["opened_at"].replace("Z", "+00:00")) == opened
    assert row["last_at"] == re.search(rb"(?m)^Sent: (\S+)", header)[1].decode()

    text = runtime.call("threads").success()
    for expected in ("Renamed Builder", "Peer Review", sender.address[:14], receiver.address[:15]):
        assert expected in text
    for hidden in ("Old Name", "private body sentinel", "forged body label", native_id):
        assert hidden not in text and hidden not in json.dumps(row)
    assert row["last_at"] and path.read_bytes() == data
    assert files_in(runtime.home) == original


def test_summary_tracks_replies_and_close_without_a_folder_rename_changing_the_topic(runtime):
    sender, receiver = runtime.codex, runtime.claude
    thread, opening = runtime.open(sender, receiver.address)
    runtime.call("ack", thread, "--re", opening, "--text", "Review", actor=receiver).success()
    row = only_row(runtime)
    assert (row["state"], row["last_type"]) == ("awaiting-answer", "ack")
    runtime.call(
        "send",
        thread,
        "--re",
        opening,
        "--type",
        "answer",
        "--body-file",
        runtime.body,
        actor=receiver,
    ).success()
    row = only_row(runtime)
    assert (row["state"], row["last_type"]) == ("open", "answer")

    runtime.call("close", thread, "--body-file", runtime.body, actor=sender).success()
    assert runtime.call("threads", "--json").data() == []
    row = only_row(runtime, "--closed")
    assert (row["topic"], row["state"], row["last_type"]) == ("scratch-review", "closed", "close")

    # A crash can leave a close published in an open folder.
    folder = runtime.home / "messages" / thread
    folder.with_name(thread + ".closed").rename(folder)
    assert only_row(runtime)["state"] == "closing"


def test_missing_current_reservation_and_bare_destination_keep_routing_identities(runtime):
    missing = runtime.register("claude:Old-Recipient")
    first, _ = runtime.open(runtime.codex, missing.address)
    slot = missing.address.replace(":", "-", 1) + ".json"
    (runtime.home / "routing" / "ids" / slot).unlink()
    bare, _ = runtime.open(runtime.claude, "codex")
    rows = {row["thread"]: row for row in runtime.call("threads", "--json").data()}
    assert rows[first]["to"] == missing.address and rows[first]["to_title"] is None
    assert rows[bare]["to"] == "codex" and rows[bare]["to_title"] is None
    assert "Old Recipient" not in runtime.call("threads").success()


def test_historical_hex_lookalike_never_inherits_current_titles(runtime):
    sender = runtime.register("claude:New-Name")
    receiver = runtime.register("codex:New-Recipient")
    thread, request = runtime.open(sender, receiver.address)
    file = runtime.home / "messages" / thread / request
    raw = file.read_bytes().replace(b"MACP: 2.1\n", b"MACP: 2.0\n")
    file.write_bytes(raw)
    row = only_row(runtime)
    assert row["state"] == "historical"
    assert row["from_title"] is None and row["to_title"] is None
    assert "New Name" not in runtime.call("threads").success()
    file.parent.rename(file.parent.with_name(thread + ".closed"))
    closed = only_row(runtime, "--closed")
    assert closed["from_title"] is None and closed["to_title"] is None


def test_human_and_json_watch_deliver_the_same_cursor_without_disclosing_other_mail(runtime):
    sender = runtime.register("claude:Original-Sender")
    receiver = runtime.register("codex:Design-Review")
    other = runtime.register("codex:Unrelated-Conversation")
    runtime.body.write_text("private body sentinel\n")
    runtime.open(sender, other.address)
    thread, request = runtime.open(sender, receiver.address)
    runtime.call("register", "--title", "Current Sender", actor=sender).success()
    result = runtime.call("watch", "--human", "--minutes", "0", "--until-event", actor=receiver)
    text = result.success()
    for expected in ("Current Sender", sender.address[:15], "scratch-review", "request"):
        assert expected.lower() in text.lower()
    assert "Original Sender" not in text and "Unrelated Conversation" not in text
    assert "private body sentinel" not in text and other.address not in text

    code, replayed = runtime.watch(receiver, "--minutes", 0, "--until-event")
    assert code == 124
    assert replayed[0] == {
        "event": "request",
        "id": f"{thread}/{request}/request",
        "thread": thread,
        "message": request,
        "claim_required": False,
        "replay": True,
    }
    assert [item["event"] for item in replayed] == ["request", "timeout"]
    ack = (
        runtime.call("ack", thread, "--re", request, "--text", "Review", actor=receiver)
        .success()
        .strip()
    )
    code, events = runtime.watch(sender, "--until-event", "--minutes", 0)
    assert code == 0
    assert any(e["event"] == "reply" and e["message"] == ack and e["type"] == "ack" for e in events)
    timed_out = runtime.call("watch", "--human", "--until-event", "--minutes", 0, actor=sender)
    assert timed_out.code == 124 and "ack" not in timed_out.out.lower()


def test_explicit_json_watch_matches_default_and_cannot_mix_with_human(runtime):
    options = ("--until-event", "--minutes", "0")
    implicit = runtime.call("watch", *options, actor=runtime.codex)
    explicit = runtime.call("watch", "--json", *options, actor=runtime.codex)
    assert implicit.code == explicit.code == 124
    assert implicit.out == explicit.out and json.loads(implicit.out)["event"] == "timeout"
    refused = runtime.call("watch", "--json", "--human", *options, actor=runtime.codex)
    assert refused.code == 2 and not refused.out


def test_damaged_and_unsupported_openings_cannot_supply_display_labels(runtime):
    sender = runtime.register("codex:Current-Session")
    thread, opening = runtime.open(sender, "claude")
    path = runtime.home / "messages" / thread / opening
    original = path.read_bytes()
    path.write_bytes(original.replace(b"MACP: 2.1\n", b"MACP: 7.0\n"))
    assert only_row(runtime)["state"] == "unsupported"
    hidden = b"should never appear as metadata"
    external = runtime.directory / "unrelated.txt"
    external.write_bytes(hidden)
    path.unlink()
    path.symlink_to(external)
    row = only_row(runtime)
    assert row["state"] == "malformed"
    assert hidden.decode() not in json.dumps(row)
    assert external.read_bytes() == hidden


def test_answer_to_a_question_does_not_finish_the_original_request(runtime):
    sender, receiver = runtime.codex, runtime.claude
    thread, opening = runtime.open(sender, receiver.address)
    runtime.call("ack", thread, "--re", opening, "--text", "Review", actor=receiver).success()
    question = (
        runtime.call(
            "send",
            thread,
            "--re",
            opening,
            "--type",
            "question",
            "--body-file",
            runtime.body,
            actor=receiver,
        )
        .success()
        .strip()
    )
    assert only_row(runtime)["state"] == "awaiting-ack"
    runtime.call(
        "send",
        thread,
        "--re",
        question,
        "--type",
        "answer",
        "--body-file",
        runtime.body,
        actor=sender,
    ).success()
    assert only_row(runtime)["state"] == "awaiting-answer"


def test_human_reply_on_a_claimed_bare_thread_names_the_respondent(runtime):
    sender = runtime.register("codex:Builder")
    peer = runtime.register("claude:Expert")
    thread, opening = runtime.open(sender, "claude")
    runtime.call("claim", thread, actor=peer).success()
    runtime.call("register", "--title", "Database Expert", actor=peer).success()
    runtime.call("ack", thread, "--re", opening, "--text", "Review", actor=peer).success()
    notice = runtime.call(
        "watch", "--human", "--until-event", "--minutes", 0, actor=sender
    ).success()
    assert "Database Expert" in notice and peer.address[:15] in notice
    assert "ack" in notice.lower()


@pytest.mark.parametrize("oversized", ["opening", "reply"])
def test_valid_large_snapshot_limits_only_the_overview(runtime, monkeypatch, capsys, oversized):
    sender, receiver = runtime.claude, runtime.codex
    # Valid UTF-8 and below the system's command argument size limit. The
    # title's wire representation alone exceeds the 64 KiB overview budget.
    title = "é" * (cli.OPENING_HEADER_LIMIT // 2 + 1)
    if oversized == "opening":
        runtime.call("register", "--title", title, actor=sender).success()
    thread, opening = runtime.open(sender, receiver.address)
    message = opening
    actor = receiver
    if oversized == "reply":
        runtime.call("register", "--title", title, actor=receiver).success()
        message = (
            runtime.call("ack", thread, "--re", opening, "--text", "Review", actor=receiver)
            .success()
            .strip()
        )
        actor = sender
    large = runtime.home / "messages" / thread / message
    assert large.stat().st_size > cli.OPENING_HEADER_LIMIT
    original_open = cli.open_regular
    reads = []

    @contextmanager
    def check_read_size(path):
        with original_open(path) as stream:
            try:
                yield stream
            finally:
                if path == large:
                    reads.append(stream.tell())
                    assert reads[-1] <= cli.OPENING_HEADER_LIMIT

    with monkeypatch.context() as local:
        local.setattr(cli, "open_regular", check_read_size)
        args = cli.parser().parse_args(["threads", "--json"])
        cli.Macp(runtime.home).list_threads(args)
    (result,) = json.loads(capsys.readouterr().out)
    assert reads
    assert result["state"] == "header-too-large"
    assert result["last_type"] is None and result["last_at"] is None
    assert result["from_title"] is None and result["to_title"] is None
    code, events = runtime.watch(actor, "--until-event", "--minutes", 0)
    assert code == 0
    assert any(e.get("message") == message for e in events)


def test_short_unterminated_opening_is_malformed(runtime):
    thread, opening = runtime.open(runtime.claude, runtime.codex.address)
    path = runtime.home / "messages" / thread / opening
    header = path.read_bytes().split(b"\n\n")[0] + b"\n"
    assert len(header) < cli.OPENING_HEADER_LIMIT
    path.write_bytes(header)
    row = only_row(runtime)
    assert row["state"] == "malformed"
    assert row["last_type"] is None and row["last_at"] is None
