"""MACP watch delivery, durable rearming, and host lifecycle contracts."""

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_macp

from macp import cli, host

FAST_WATCH = "import sys; from macp import cli; cli.POLL_SECONDS = 0.02; sys.exit(cli.main())"
WATCH_SAVE_GATE = """
import os
import sys
import time
from pathlib import Path
from macp import cli

root = Path(os.environ['MACP_HOME'])
save = cli.Macp.save_watch_poll

def pause_save(self, *args):
    (root / 'watch-before-save').touch()
    deadline = time.monotonic() + 8
    while not (root / 'watch-resume-save').exists():
        if time.monotonic() >= deadline:
            raise RuntimeError('test did not release the watch save gate')
        time.sleep(0.01)
    return save(self, *args)

cli.Macp.save_watch_poll = pause_save
sys.exit(cli.main())
"""


@pytest.fixture
def messaging():
    harness = test_macp.MacpTests()
    try:
        harness.setUp()
        original_call = harness.call

        def call(*args, **options):
            try:
                result = original_call(*args, **options)
            except subprocess.TimeoutExpired:
                pytest.fail(f"Timed out in isolated MACP command {args[0]}", pytrace=False)
            session = options.get("session")
            if session and (session[1] in result.stdout or session[1] in result.stderr):
                pytest.fail("The CLI exposed a registration token", pytrace=False)
            return result

        harness.call = call
        yield harness
    finally:
        harness.doCleanups()


def watch_events(result, *, code=0):
    actual_code = result.returncode
    assert actual_code == code, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines()]


def check_once(messaging, session, *, timed_out=False):
    result = messaging.call(
        "watch", "--until-event", "--minutes", "0", session=session, check=False
    )
    return watch_events(result, code=124 if timed_out else 0)


def cursor_path(messaging, session):
    return messaging.home / "state" / f"{session[0].replace(':', '-', 1)}.json"


def read_cursor(messaging, session):
    raw = cursor_path(messaging, session).read_bytes()
    token = session[1].encode()
    if token in raw:
        pytest.fail("The watch cursor exposed a registration token", pytrace=False)
    cursor = json.loads(raw)
    assert cursor["generation"] == hashlib.sha256(token).hexdigest()
    return cursor


def fresh(events):
    return [item for item in events if not item.get("replay") and item["event"] != "timeout"]


def assert_timed_out(events):
    assert events[-1]["event"] == "timeout"
    assert not fresh(events)


@contextmanager
def fast_watch(messaging, session, *options, driver=FAST_WATCH):
    command = messaging.command("watch", *options, session=session)[len(test_macp.CLI) :]
    with subprocess.Popen(
        [sys.executable, "-c", driver, *command],
        env=messaging.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()


def await_cursor(messaging, session):
    await_path(cursor_path(messaging, session), "Watch did not persist its first scan")


def await_path(path, description):
    deadline = time.monotonic() + 4
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists(), description


def finish_watch(process, *, code=0):
    try:
        stdout, stderr = process.communicate(timeout=4)
    except subprocess.TimeoutExpired:
        pytest.fail("Watch subprocess did not exit", pytrace=False)
    return watch_events(
        subprocess.CompletedProcess([], process.returncode, stdout, stderr), code=code
    )


def test_until_event_delivers_the_whole_first_batch(messaging):
    sender, receiver = messaging.users()
    opening = {messaging.open(sender, receiver[0], topic) for topic in ("first", "second")}

    batch = check_once(messaging, receiver)
    assert {(item["thread"], item["message"]) for item in batch} == opening
    assert all(item["event"] == "request" and not item.get("replay") for item in batch)
    assert len(batch) == len(opening)

    saved = read_cursor(messaging, receiver)
    assert saved["schema"] == 1
    assert set(saved["delivered"]) == {item["id"] for item in batch}


def test_request_arriving_between_rearms_is_fresh_exactly_once(messaging):
    sender, receiver = messaging.users()
    old_thread, old_first = messaging.open(sender, receiver[0], "before-the-gap")
    first = check_once(messaging, receiver)
    assert len(first) == 1 and first[0]["message"] == old_first

    new_thread, new_first = messaging.open(sender, receiver[0], "during-the-gap")
    second = check_once(messaging, receiver)
    assert {item["thread"] for item in second} == {old_thread, new_thread}
    assert [(item["event"], item["message"]) for item in fresh(second)] == [("request", new_first)]
    replay = [item for item in second if item.get("replay")]
    assert [item["id"] for item in replay] == [first[0]["id"]]

    third = check_once(messaging, receiver, timed_out=True)
    assert_timed_out(third)
    assert {item["thread"] for item in third if item.get("replay")} == {old_thread, new_thread}


def test_reply_progress_answer_and_finished_close_do_not_repeat_after_restart(messaging):
    sender, receiver = messaging.users()
    thread, first = messaging.open(sender, receiver[0])
    messaging.ack(receiver, thread, first)
    messaging.send(
        receiver,
        thread,
        first,
        "progress",
        next_by=test_macp.utc(test_macp.clock() + timedelta(minutes=5)),
    )
    replies = check_once(messaging, sender)
    assert sorted((item["event"], item["type"]) for item in replies) == [
        ("reply", "ack"),
        ("reply", "progress"),
    ]
    assert_timed_out(check_once(messaging, sender, timed_out=True))

    message = messaging.send(receiver, thread, first).stdout.strip()
    answer = check_once(messaging, sender)
    assert [(item["event"], item["type"], item["message"]) for item in answer] == [
        ("reply", "answer", message)
    ]
    assert_timed_out(check_once(messaging, sender, timed_out=True))

    messaging.close(sender, thread)
    close = check_once(messaging, receiver)
    assert len(close) == 1 and close[0]["event"] == "close"
    assert_timed_out(check_once(messaging, receiver, timed_out=True))


def test_unresolved_request_and_owed_replay_without_triggering_until_event(messaging):
    sender, receiver = messaging.users()
    thread, first = messaging.open(sender, receiver[0])
    request = check_once(messaging, receiver)
    assert len(request) == 1 and request[0]["event"] == "request"
    with fast_watch(messaging, receiver, "--until-event", "--minutes", "0.003") as watcher:
        repeated_request = finish_watch(watcher, code=124)
    assert_timed_out(repeated_request)
    assert [(item["event"], item["id"]) for item in repeated_request if item.get("replay")] == [
        ("request", request[0]["id"])
    ]

    messaging.ack(receiver, thread, first)
    owed = check_once(messaging, receiver)
    assert len(owed) == 1 and owed[0]["event"] == "owed"
    assert owed[0]["id"] != request[0]["id"]
    repeated_owed = check_once(messaging, receiver, timed_out=True)
    assert_timed_out(repeated_owed)
    assert [(item["event"], item["id"]) for item in repeated_owed if item.get("replay")] == [
        ("owed", owed[0]["id"])
    ]

    messaging.send(receiver, thread, first)
    terminal = check_once(messaging, receiver, timed_out=True)
    assert [item["event"] for item in terminal] == ["timeout"]


def test_unfinished_close_replays_until_the_initiator_finishes_it(messaging):
    sender, receiver = messaging.users()
    thread, _ = messaging.open(sender, receiver[0])
    messaging.close(sender, thread)
    (messaging.inbox / (thread + ".closed")).rename(messaging.inbox / thread)

    first = check_once(messaging, sender)
    assert [(item["event"], item["stage"]) for item in first] == [("close", "unfinished")]
    restarted = check_once(messaging, sender, timed_out=True)
    assert_timed_out(restarted)
    assert [item["id"] for item in restarted if item.get("replay")] == [first[0]["id"]]

    messaging.call("clean", session=sender)
    assert [item["event"] for item in check_once(messaging, sender, timed_out=True)] == ["timeout"]


def test_displaced_watcher_cannot_reuse_cursor_for_same_named_registration(messaging):
    sender, receiver = messaging.users()
    thread, _ = messaging.open(sender, receiver[0])
    with fast_watch(messaging, receiver, "--minutes", "0.5") as watcher:
        await_cursor(messaging, receiver)
        old_cursor = read_cursor(messaging, receiver)
        replacement = messaging.register(receiver[0], "Beta")
        emitted = finish_watch(watcher, code=1)
    assert [item["event"] for item in emitted] == ["request", "displaced"]
    refused = messaging.call(
        "watch", "--until-event", "--minutes", "0", session=receiver, check=False
    )
    assert [item["event"] for item in watch_events(refused, code=1)] == ["displaced"]

    next_batch = check_once(messaging, replacement)
    assert [(item["event"], item["thread"]) for item in next_batch] == [("request", thread)]
    assert not next_batch[0].get("replay")
    new_cursor = read_cursor(messaging, replacement)
    assert new_cursor["generation"] != old_cursor["generation"]
    restarted = check_once(messaging, replacement, timed_out=True)
    assert_timed_out(restarted)
    assert [item["id"] for item in restarted if item.get("replay")] == [next_batch[0]["id"]]


def test_invalid_watch_token_displaces_without_creating_state(messaging):
    _, receiver = messaging.users()
    first = "0" if not receiver[1].startswith("0") else "1"
    invalid = (receiver[0], first * 32)
    result = messaging.call(
        "watch", "--until-event", "--minutes", "0", session=invalid, check=False
    )
    assert [item["event"] for item in watch_events(result, code=1)] == ["displaced"]
    assert not (messaging.home / "state").exists()


def test_watch_migrates_the_old_cursor_without_persisting_registration_token(messaging):
    sender, receiver = messaging.users()
    thread, first = messaging.open(sender, receiver[0])
    state = cursor_path(messaging, receiver)
    state.parent.mkdir()
    state.write_text(json.dumps({"token": receiver[1], "timers": {}}) + "\n")

    batch = check_once(messaging, receiver)
    assert [(item["event"], item["thread"], item["message"]) for item in batch] == [
        ("request", thread, first)
    ]
    decoded = read_cursor(messaging, receiver)
    assert decoded["schema"] == 1
    assert decoded["delivered"] == [batch[0]["id"]]
    assert isinstance(decoded["timers"], dict)
    assert "token" not in decoded
    assert_timed_out(check_once(messaging, receiver, timed_out=True))


def test_delivery_cursor_survives_a_same_generation_title_rename(messaging):
    sender, receiver = messaging.users()
    thread, _ = messaging.open(sender, "codex")
    messaging.call("claim", thread, session=receiver)
    messaging.close(sender, thread)
    batch = check_once(messaging, receiver)
    assert [(item["event"], item["thread"]) for item in batch] == [("close", thread + ".closed")]
    original = read_cursor(messaging, receiver)

    messaging.call("register", "--title", "Beta renamed", session=receiver)
    renamed = ("codex:beta-renamed", receiver[1])
    assert_timed_out(check_once(messaging, renamed, timed_out=True))
    renamed_cursor = read_cursor(messaging, renamed)
    assert renamed_cursor["generation"] == original["generation"]
    assert renamed_cursor["delivered"] == original["delivered"]


def test_title_rename_between_print_and_save_preserves_delivered_batch(
    messaging, monkeypatch, capsys
):
    sender, receiver = messaging.users()
    thread, _ = messaging.open(sender, "codex")
    messaging.call("claim", thread, session=receiver)
    messaging.close(sender, thread)
    watcher = cli.Macp(messaging.home)
    original_save = watcher.save_watch_poll
    delivered = []

    def rename_before_save(*args):
        batch = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [(item["event"], item["thread"]) for item in batch] == [
            ("close", thread + ".closed")
        ]
        delivered.extend(item["id"] for item in batch)
        messaging.call("register", "--title", "Beta renamed", session=receiver)
        original_save(*args)

    monkeypatch.setattr(watcher, "save_watch_poll", rename_before_save)
    args = cli.parser().parse_args(
        messaging.command("watch", "--until-event", "--minutes", "0", session=receiver)[
            len(test_macp.CLI) :
        ]
    )
    code = watcher.watch(args)
    assert code == 0
    assert len(delivered) == 1
    renamed = ("codex:beta-renamed", receiver[1])
    assert read_cursor(messaging, renamed)["delivered"] == delivered
    assert_timed_out(check_once(messaging, renamed, timed_out=True))


def test_overlapping_watches_exit_fresh_for_one_reply_only(messaging):
    sender, receiver = messaging.users()
    thread, first = messaging.open(sender, receiver[0])
    answer = messaging.send(receiver, thread, first).stdout.strip()

    with fast_watch(
        messaging, sender, "--until-event", "--minutes", "0", driver=WATCH_SAVE_GATE
    ) as watcher:
        await_path(messaging.home / "watch-before-save", "First watch did not reach save")
        assert_timed_out(check_once(messaging, sender, timed_out=True))
        (messaging.home / "watch-resume-save").touch()
        batch = finish_watch(watcher)

    assert [(item["event"], item["message"]) for item in batch] == [("reply", answer)]
    assert read_cursor(messaging, sender)["delivered"] == [batch[0]["id"]]
    assert_timed_out(check_once(messaging, sender, timed_out=True))


def test_messaging_and_watch_remain_usable_with_symlink_runtime_root(messaging, tmp_path):
    alias = tmp_path / "macp-alias"
    alias.symlink_to(messaging.home, target_is_directory=True)
    messaging.env["MACP_HOME"] = str(alias)
    sender, receiver = messaging.users()
    thread, first = messaging.open(sender, receiver[0])
    batch = check_once(messaging, receiver)
    assert [(item["event"], item["thread"]) for item in batch] == [("request", thread)]
    messaging.send(receiver, thread, first)
    assert [item["type"] for item in check_once(messaging, sender)] == ["answer"]
    assert read_cursor(messaging, receiver)["delivered"]


def test_watch_can_store_a_cursor_in_a_symlinked_state_directory(messaging, tmp_path):
    state_dir = tmp_path / "existing-state"
    state_dir.mkdir()
    state = messaging.home / "state"
    state.symlink_to(state_dir, target_is_directory=True)
    sender, receiver = messaging.users()
    thread, first = messaging.open(sender, receiver[0])

    batch = check_once(messaging, receiver)
    assert [(item["event"], item["thread"], item["message"]) for item in batch] == [
        ("request", thread, first)
    ]
    assert state.is_symlink()
    assert (state_dir / cursor_path(messaging, receiver).name).is_file()
    assert read_cursor(messaging, receiver)["delivered"] == [batch[0]["id"]]
    restarted = check_once(messaging, receiver, timed_out=True)
    assert_timed_out(restarted)
    assert [item["id"] for item in restarted if item.get("replay")] == [batch[0]["id"]]


@pytest.mark.parametrize("state_is_symlink", [False, True])
def test_watch_refuses_a_symlinked_registration_cursor(messaging, tmp_path, state_is_symlink):
    sender, receiver = messaging.users()
    messaging.open(sender, receiver[0])
    external_cursor = tmp_path / "outside-cursor.json"
    original = json.dumps(
        {
            "schema": 1,
            "generation": hashlib.sha256(receiver[1].encode()).hexdigest(),
            "delivered": [],
            "timers": {},
        }
    )
    external_cursor.write_text(original)
    path = cursor_path(messaging, receiver)
    if state_is_symlink:
        existing = tmp_path / "existing-state"
        existing.mkdir()
        path.parent.symlink_to(existing, target_is_directory=True)
    else:
        path.parent.mkdir()
    path.symlink_to(external_cursor)

    result = messaging.call(
        "watch", "--until-event", "--minutes", "0", session=receiver, check=False
    )
    events = watch_events(result, code=3)
    assert [item["event"] for item in events] == ["error"]
    assert "regular file" in events[0]["reason"]
    assert path.is_symlink()
    assert external_cursor.read_text() == original


@pytest.mark.parametrize("pid", ["0", "-1", "not-a-pid"])
def test_host_pid_requires_positive_process_id(messaging, pid):
    _, receiver = messaging.users()
    result = messaging.call("watch", "--host-pid", pid, session=receiver, check=False)
    assert result.returncode == 2
    assert "pid" in result.stderr.lower()
    assert "traceback" not in result.stderr.lower()


def test_explicit_minutes_cannot_be_combined_with_host_pid(messaging):
    _, receiver = messaging.users()
    result = messaging.call(
        "watch", "--host-pid", str(os.getpid()), "--minutes", "60", session=receiver, check=False
    )
    assert result.returncode == 2
    assert "--minutes" in result.stderr
    assert "--host-pid" in result.stderr


@pytest.mark.parametrize("mode", ["one-shot", "host", "legacy"])
def test_runtime_error_has_separate_status_in_launcher_modes(messaging, mode):
    _, receiver = messaging.users()
    (messaging.home / "state").touch()
    flags = {
        "one-shot": ("--until-event", "--minutes", "0"),
        "host": ("--host-pid", str(os.getpid())),
        "legacy": ("--minutes", "0"),
    }
    result = messaging.call("watch", *flags[mode], session=receiver, check=False)
    events = watch_events(result, code=1 if mode == "legacy" else 3)
    assert [item["event"] for item in events] == ["error"]


def test_dead_host_exits_before_scanning_or_refreshing_registration(messaging):
    sender, receiver = messaging.users()
    messaging.open(sender, receiver[0])
    record = messaging.registry / "codex-beta"
    prior = record.read_bytes()
    with subprocess.Popen([sys.executable, "-c", "pass"]) as host:
        host.wait(timeout=3)
        pid = host.pid

    batch = watch_events(
        messaging.call("watch", "--host-pid", str(pid), session=receiver, check=False), code=4
    )
    assert [(item["event"], item["pid"]) for item in batch] == [("host-exited", pid)]
    if record.read_bytes() != prior:
        pytest.fail("Watch refreshed a registration after the host exited", pytrace=False)
    assert not cursor_path(messaging, receiver).exists()


def test_inaccessible_host_exits_before_scanning(messaging, monkeypatch, capsys):
    sender, receiver = messaging.users()
    messaging.open(sender, receiver[0])
    record = messaging.registry / "codex-beta"
    prior = record.read_bytes()

    def inaccessible(pid, signal):
        assert (pid, signal) == (1234, 0)
        raise PermissionError("fixture permission failure")

    monkeypatch.setattr(host, "os", SimpleNamespace(kill=inaccessible))
    args = cli.parser().parse_args(
        messaging.command("watch", "--host-pid", "1234", session=receiver)[len(test_macp.CLI) :]
    )
    code = cli.Macp(messaging.home).watch(args)
    assert code == 4
    event = json.loads(capsys.readouterr().out)
    assert (event["event"], event["pid"]) == ("host-exited", 1234)
    if record.read_bytes() != prior:
        pytest.fail("Watch refreshed a registration for an inaccessible host", pytrace=False)
    assert not cursor_path(messaging, receiver).exists()


def test_one_shot_watch_exits_on_fresh_event_while_host_remains_alive(messaging):
    sender, receiver = messaging.users()
    thread, _ = messaging.open(sender, receiver[0])
    with fast_watch(
        messaging, receiver, "--until-event", "--host-pid", str(os.getpid())
    ) as watcher:
        batch = finish_watch(watcher)
    assert [(item["event"], item["thread"]) for item in batch] == [("request", thread)]


def test_watcher_stops_successfully_when_a_live_host_exits(messaging):
    sender, receiver = messaging.users()
    thread, _ = messaging.open(sender, receiver[0])
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as host:
        try:
            with fast_watch(messaging, receiver, "--host-pid", str(host.pid)) as watcher:
                await_cursor(messaging, receiver)
                assert watcher.poll() is None
                host.stdin.close()
                host.wait(timeout=3)
                batch = finish_watch(watcher, code=4)
        finally:
            if host.poll() is None:
                host.kill()
    assert [item["event"] for item in batch] == ["request", "host-exited"]
    assert batch[0]["thread"] == thread
    assert batch[-1]["pid"] == host.pid


@pytest.mark.parametrize("late_identity", [None, (22, 30)], ids=["exit", "pid-reuse"])
def test_host_mode_survives_sixty_minutes_and_stops_with_original_host(
    messaging, monkeypatch, capsys, late_identity
):
    _, receiver = messaging.users()
    moment = 0
    scans = []

    def sleep(_seconds):
        nonlocal moment
        moment += 3601
        if moment > 10803:
            pytest.fail("Watch did not stop after the original host exited", pytrace=False)

    def host_identity(pid):
        assert pid == 1234
        if moment < 7202:
            return (11, 30)
        return late_identity if moment == 7202 else None

    def scan(_args, generation):
        scans.append(moment)
        return cli.WatchPoll("codex-beta", "", [], {}, cli.WatchCursor(generation, set(), {}))

    watcher = cli.Macp(messaging.home)
    monkeypatch.setattr(cli, "host_identity", host_identity)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: moment, sleep=sleep))
    monkeypatch.setattr(watcher, "scan", scan)
    args = cli.parser().parse_args(
        messaging.command("watch", "--host-pid", "1234", session=receiver)[len(test_macp.CLI) :]
    )

    code = watcher.watch(args)
    assert code == 4
    assert scans == [0, 3601]
    event = json.loads(capsys.readouterr().out)
    assert (event["event"], event["pid"]) == ("host-exited", 1234)


def test_cleaned_same_second_thread_keeps_its_close_identity(messaging, monkeypatch, capsys):
    sender, receiver = messaging.users()
    clock = [cli.now().replace(microsecond=0) + timedelta(seconds=1)]
    monkeypatch.setattr(cli, "now", lambda: clock[0])
    monkeypatch.setattr(
        cli.time,
        "sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + timedelta(seconds=seconds)),
    )
    monkeypatch.setenv("MACP_HOME", str(messaging.home))

    def invoke(*arguments, session, code=0):
        argv = messaging.command(*arguments, session=session)[len(test_macp.CLI) :]
        monkeypatch.setattr(sys, "argv", ["macp", *argv])
        assert cli.main() == code
        return capsys.readouterr().out.strip()

    def open_and_close():
        thread = invoke(
            "open",
            "--global",
            "--to",
            receiver[0],
            "--topic",
            "same-second",
            "--body-file",
            str(messaging.text),
            session=sender,
        )
        invoke("close", thread, "--body-file", str(messaging.close_text), session=sender)
        return thread

    first = open_and_close()
    old = json.loads(invoke("watch", "--until-event", "--minutes", "0", session=receiver))
    invoke("clean", session=receiver)
    assert not (messaging.inbox / (first + ".closed")).exists()

    second = open_and_close()
    assert second != first
    recent = json.loads(invoke("watch", "--until-event", "--minutes", "0", session=receiver))
    assert (recent["event"], recent["thread"]) == ("close", second + ".closed")
    assert recent["id"] != old["id"]
    quiet = invoke("watch", "--until-event", "--minutes", "0", session=receiver, code=124)
    assert json.loads(quiet)["event"] == "timeout"
