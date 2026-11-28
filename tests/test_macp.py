"""MACP messaging and registry CLI tests. Every case uses a temporary MACP_HOME."""

import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from macp import PROTOCOL_VERSION, __version__, cli

CLI = [sys.executable, "-m", "macp.cli"]
ACK = "review the protocol"
BODY = "Here are the findings."
CLOSE = "The review is recorded.\n\nClosed. No reply needed."


def utc(moment):
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def clock():
    return datetime.now(timezone.utc)


class MacpTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="macp-test-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = {**os.environ, "MACP_HOME": str(self.home)}
        self.inbox = self.home / "messages"
        self.registry = self.home / "agent-sessions"
        self.project = "/scratch/macp"
        self.text = self.home / "body.txt"
        self.text.write_text(BODY + "\n")
        self.close_text = self.home / "close.txt"
        self.close_text.write_text(CLOSE + "\n")

    def call(self, *args, session=None, check=True):
        result = subprocess.run(
            self.command(*args, session=session),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=16,
        )
        if check:
            self.assertEqual(result.returncode, 0, f"{args}: {result.stderr}")
        return result

    def command(self, *args, session=None):
        options = ["--as", session[0], "--token", session[1]] if session else []
        return [*CLI, *args, *options]

    def register(self, address, title, *, seat=None, test_only=False):
        extra = ["--seat", seat] if seat else []
        if test_only:
            extra.append("--test-only")
        token = self.call(
            "register", "--as", address, "--title", title, "--project", self.project, *extra
        ).stdout.strip()
        self.assertRegex(token, r"^[a-f0-9]{32}$")
        return address, token

    def users(self):
        return self.register("claude:alpha", "Alpha", seat="AA"), self.register(
            "codex:beta", "Beta", seat="BB"
        )

    def open(self, origin, target, topic="protocol-review"):
        name = self.call(
            "open", "--to", target, "--topic", topic, "--body-file", str(self.text), session=origin
        ).stdout.strip()
        self.assertRegex(name, r"^[0-9]{8}T[0-9]{6}Z__")
        (first,) = (self.inbox / name).glob("*.md")
        return name, first.name

    def ack(self, session, thread, reference, *, check=True):
        return self.call(
            "ack", thread, "--re", reference, "--text", ACK, session=session, check=check
        )

    def send(self, session, thread, request, kind="answer", *, next_by=None, check=True):
        extra = ["--next-by", next_by] if next_by else []
        return self.call(
            "send",
            thread,
            "--re",
            request,
            "--type",
            kind,
            "--body-file",
            str(self.text),
            *extra,
            session=session,
            check=check,
        )

    def close(self, origin, thread, *, check=True):
        return self.call(
            "close", thread, "--body-file", str(self.close_text), session=origin, check=check
        )

    def scan(self, session):
        return [
            json.loads(line)
            for line in self.call("watch", "--minutes", "0", session=session).stdout.splitlines()
        ]

    def start_watch(self, session, *, fast=False):
        args = self.command("watch", "--minutes", "0.25", session=session)
        if fast:
            # Keep the watcher logic and real clock. Shorten only the test poll interval.
            driver = (
                "import sys; from macp import cli; cli.POLL_SECONDS = 0.02; sys.exit(cli.main())"
            )
            args = [sys.executable, "-c", driver, *args[len(CLI) :]]
        process = subprocess.Popen(
            args, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        lines = queue.Queue()

        def collect():
            for line in process.stdout:
                lines.put(json.loads(line))
            lines.put(None)

        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        self.addCleanup(self.stop_watch, process, reader)
        return process, lines

    @staticmethod
    def stop_watch(process, reader):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        reader.join(timeout=2)
        process.stdout.close()
        process.stderr.close()

    def event_of(self, lines, kind, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                item = lines.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty:
                break
            if item is None:
                break
            if item["event"] == kind:
                return item
        self.fail(f"watch did not report {kind}")

    def change_header(self, path, field, value):
        text = path.read_text()
        pattern = rf"(?m)^{re.escape(field)}: [^\n]*$"
        replaced, count = re.subn(pattern, f"{field}: {value}", text)
        self.assertEqual(count, 1)
        path.write_text(replaced)

    def assert_refused(self, result, reason):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(reason, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_round_trip_in_each_direction(self):
        alpha, beta = self.users()
        for origin, target in [(alpha, beta), (beta, alpha)]:
            with self.subTest(origin=origin[0]):
                thread, first = self.open(origin, target[0])
                inbound = next(item for item in self.scan(target) if item["event"] == "request")
                self.assertEqual(inbound["message"], first)
                self.assertFalse(inbound["claim_required"])

                ack = self.ack(target, thread, first).stdout.strip()
                progress = self.send(
                    target,
                    thread,
                    first,
                    "progress",
                    next_by=utc(clock() + timedelta(minutes=15)),
                ).stdout.strip()
                self.assertTrue(any(item["event"] == "owed" for item in self.scan(target)))
                self.assertEqual(
                    {item["type"] for item in self.scan(origin) if item["event"] == "reply"},
                    {"ack", "progress"},
                )
                answer = self.send(target, thread, first).stdout.strip()
                self.assertEqual(len({ack, progress, answer}), 3)
                self.assertFalse(any(item["event"] == "owed" for item in self.scan(target)))
                self.assertEqual(
                    {item["type"] for item in self.scan(origin) if item["event"] == "reply"},
                    {"answer"},
                )
                self.assertEqual(self.send(target, thread, first).stdout, "")
                self.close(origin, thread)
                self.close(origin, thread)
                self.assertTrue(any(item["event"] == "close" for item in self.scan(target)))
                self.assert_refused(self.send(target, thread, first, check=False), "closed")
                self.assertFalse((self.inbox / thread).exists())
                self.call("clean", session=target)
                self.call("clean", session=target)
                self.assertFalse((self.inbox / (thread + ".closed")).exists())

    def test_idle_watch_picks_up_a_new_thread(self):
        alpha, beta = self.users()
        _, events = self.start_watch(beta)
        state = self.home / "state" / "codex-beta.json"
        end = time.monotonic() + 3
        while not state.exists() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(state.exists(), "the wait never completed its initial scan")
        thread, first = self.open(alpha, beta[0])
        event = self.event_of(events, "request")
        self.assertEqual((event["thread"], event["message"]), (thread, first))

    def test_claim_race_test_only_and_confirmed_release(self):
        alpha, beta = self.users()
        other = self.register("codex:other", "Other")
        test = self.register("codex:test", "Test", test_only=True)
        thread, first = self.open(alpha, "codex")
        waiting = next(item for item in self.scan(beta) if item["event"] == "request")
        self.assertTrue(waiting["claim_required"])
        self.assertFalse(any(item["event"] == "request" for item in self.scan(test)))
        self.assert_refused(self.call("claim", thread, session=test, check=False), "eligible")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda user: self.call("claim", thread, session=user, check=False),
                    [beta, other],
                )
            )
        self.assertEqual(sorted(result.returncode for result in results), [0, 1])
        winner, loser = (beta, other) if results[0].returncode == 0 else (other, beta)
        self.assertTrue(
            (self.inbox / thread / "claimed-by").read_text().startswith(" ".join(winner))
        )
        self.assert_refused(self.ack(loser, thread, first, check=False), "participant")
        self.assert_refused(
            self.call("release-claim", thread, "--expect", winner[1], session=alpha, check=False),
            "confirmation",
        )
        self.assert_refused(
            self.call(
                "release-claim",
                thread,
                "--expect",
                loser[1],
                "--operator-confirmed",
                session=alpha,
                check=False,
            ),
            "does not match",
        )
        self.assert_refused(
            self.call(
                "release-claim",
                thread,
                "--expect",
                winner[1],
                "--operator-confirmed",
                session=winner,
                check=False,
            ),
            "initiator",
        )
        self.call(
            "release-claim", thread, "--expect", winner[1], "--operator-confirmed", session=alpha
        )
        self.call("claim", thread, session=loser)
        self.ack(loser, thread, first)
        follow_up = self.send(alpha, thread, first, "request").stdout.strip()
        self.ack(loser, thread, follow_up)

    def test_same_second_ack_and_answer(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        # Use the real write paths under a fixed clock so this case does not depend on
        # the alignment of consecutive shell commands with a one-second boundary.
        driver = """
import sys
from macp import cli
from datetime import datetime, timezone
address, token, thread, reference, body = sys.argv[1:]
cli.now = lambda: datetime(2030, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
for args in [
    ["ack", thread, "--re", reference, "--text", "review the protocol"],
    ["send", thread, "--re", reference, "--type", "answer", "--body-file", body],
]:
    sys.argv = ["macp", *args, "--as", address, "--token", token]
    assert cli.main() == 0
"""
        result = subprocess.run(
            [sys.executable, "-c", driver, *beta, thread, first, str(self.text)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        names = result.stdout.splitlines()
        self.assertEqual(
            names, ["20300102T100000Z__codex:beta__1.md", "20300102T100000Z__codex:beta__2.md"]
        )
        self.assertTrue(all((self.inbox / thread / name).is_file() for name in names))

    def test_watch_restart_replays_request_and_owed_until_answered(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        process, events = self.start_watch(beta)
        request = self.event_of(events, "request")
        process.kill()
        process.wait(timeout=3)
        replay = next(item for item in self.scan(beta) if item["event"] == "request")
        self.assertEqual(request["id"], replay["id"])
        self.ack(beta, thread, first)
        self.ack(beta, thread, first)
        self.assertEqual(len(list((self.inbox / thread).glob("*.md"))), 2)
        for _ in range(2):
            self.assertEqual(
                next(item for item in self.scan(beta) if item["event"] == "owed")["message"], first
            )
        self.send(beta, thread, first)
        self.assertFalse(any(item["event"] in {"owed", "request"} for item in self.scan(beta)))

    def test_timers_fire_without_any_new_messages(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        path = self.inbox / thread / first
        self.change_header(path, "Sent", utc(clock() - timedelta(minutes=5) + timedelta(seconds=1)))
        _, events = self.start_watch(alpha, fast=True)
        self.assertEqual(self.event_of(events, "no-ack-5", timeout=3)["message"], first)
        self.change_header(
            path, "Sent", utc(clock() - timedelta(minutes=30) + timedelta(seconds=1))
        )
        event = self.event_of(events, "missed", timeout=3)
        self.assertEqual((event["message"], event["reason"]), (first, "ACK due"))
        self.assertEqual(
            [item.name for item in path.parent.iterdir() if item.suffix == ".md"], [first]
        )

    def test_parallel_publishes_get_distinct_sender_sequences(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        jobs = [
            lambda: self.ack(beta, thread, first),
            lambda: self.send(alpha, thread, first, "request"),
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            names = [result.stdout.strip() for result in pool.map(lambda job: job(), jobs)]
        self.assertEqual(
            {name.split("__", 1)[1] for name in names},
            {
                "codex:beta__1.md",
                "claude:alpha__2.md",
            },
        )

    def test_close_interrupted_after_writing_close_is_recoverable(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        self.close(alpha, thread)
        opened = self.inbox / thread
        closed = self.inbox / (thread + ".closed")
        closed.rename(opened)
        self.assert_refused(self.send(beta, thread, first, check=False), "closing")
        for _ in range(2):
            event = next(item for item in self.scan(alpha) if item["event"] == "close")
            self.assertEqual((event["thread"], event["stage"]), (thread, "unfinished"))
        self.call("clean", session=alpha)
        self.assertFalse(opened.exists())
        self.assertTrue(closed.is_dir())
        self.call("clean", session=beta)
        self.assertFalse(closed.exists())

    def test_external_close_between_temporary_write_and_publication(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        driver = """
import os, sys
from macp import cli
from pathlib import Path
thread, reference, address, token = sys.argv[1:]
link = os.link
def close_before_link(source, destination):
    folder = Path(source).parent
    folder.rename(folder.with_name(folder.name + ".closed"))
    return link(source, destination)
os.link = close_before_link
sys.argv = ["macp", "ack", thread, "--re", reference, "--text", "review",
            "--as", address, "--token", token]
sys.exit(cli.main())
"""
        result = subprocess.run(
            [sys.executable, "-c", driver, thread, first, *beta],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assert_refused(result, "No such file")
        self.assertFalse((self.inbox / thread).exists())
        self.assertEqual(
            [path.name for path in (self.inbox / (thread + ".closed")).iterdir()], [first]
        )

    def test_close_and_send_race_leaves_no_open_or_partial_thread(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        with ThreadPoolExecutor(max_workers=2) as pool:
            answer = pool.submit(self.send, beta, thread, first, check=False)
            close = pool.submit(self.close, alpha, thread)
            close.result()
            result = answer.result()
        closed = self.inbox / (thread + ".closed")
        self.assertFalse((self.inbox / thread).exists())
        self.assertTrue(closed.is_dir())
        self.assertFalse(any(path.name.startswith(".") for path in closed.iterdir()))
        markers = [path for path in closed.glob("*.md") if "Type: close\n" in path.read_text()]
        self.assertEqual(len(markers), 1)
        if result.returncode == 0:
            self.assertTrue((closed / result.stdout.strip()).is_file())
        else:
            self.assert_refused(result, "closed")
        self.assert_refused(self.send(beta, thread, first, check=False), "closed")

    def test_named_takeover_and_displaced_claimant(self):
        alpha, beta = self.users()
        named, first = self.open(alpha, beta[0], "named-review")
        self.ack(beta, named, first)
        bare, bare_first = self.open(alpha, "codex", "bare-review")
        self.call("claim", bare, session=beta)
        process, events = self.start_watch(beta, fast=True)
        self.assertEqual(self.event_of(events, "owed")["message"], first)
        newer = self.register(beta[0], "Beta", seat="BB")
        self.assertNotEqual(beta[1], newer[1])
        self.event_of(events, "displaced")
        self.assertEqual(process.wait(timeout=3), 1)
        self.assert_refused(self.ack(beta, bare, bare_first, check=False), "displaced")
        self.assert_refused(self.ack(newer, bare, bare_first, check=False), "participant")
        self.assertTrue(any(item["event"] == "owed" for item in self.scan(newer)))
        self.send(newer, named, first)

    def test_seat_recipient_and_stranger(self):
        alpha, beta = self.users()
        stranger = self.register("codex:stranger", "Stranger")
        thread, first = self.open(alpha, "codex.BB")
        self.assert_refused(self.ack(stranger, thread, first, check=False), "participant")
        self.assert_refused(self.close(beta, thread, check=False), "initiator")
        self.ack(beta, thread, first)
        answer = self.send(beta, thread, first).stdout.strip()
        self.assertIn("From: codex.BB\n", (self.inbox / thread / answer).read_text())

    def test_seat_origin_can_follow_up_using_its_registered_name(self):
        alpha, beta = self.users()
        thread, first = self.open(("claude.AA", alpha[1]), beta[0])
        self.ack(beta, thread, first)
        follow_up = self.send(alpha, thread, first, "request").stdout.strip()
        self.assertIn("From: claude.AA\n", (self.inbox / thread / follow_up).read_text())
        self.ack(beta, thread, follow_up)
        self.send(beta, thread, follow_up)

    def test_newest_active_seat_holder_wins_and_older_watch_is_displaced(self):
        alpha, beta = self.users()
        newest = self.register("codex:new-holder", "New holder", seat="BB")
        self.register("codex:seat-test", "Seat test", seat="BB", test_only=True)
        inactive = self.register("codex:inactive", "Inactive", seat="BB")
        self.change_header(
            self.registry / "codex-inactive", "last-scan", utc(clock() - timedelta(hours=2))
        )
        thread, first = self.open(alpha, "codex.BB")
        old = self.call("watch", "--minutes", "0", session=beta, check=False)
        self.assertEqual(json.loads(old.stdout)["reason"], "seat")
        self.assert_refused(self.ack(beta, thread, first, check=False), "participant")
        self.assertEqual(
            next(item for item in self.scan(newest) if item["event"] == "request")["message"], first
        )
        self.ack(newest, thread, first)
        self.assert_refused(self.ack(inactive, thread, first, check=False), "participant")

    def test_unresolved_seat_is_reported_to_the_asker(self):
        alpha, _ = self.users()
        thread, _ = self.open(alpha, "codex.CC")
        conflict = next(item for item in self.scan(alpha) if item["event"] == "seat-conflict")
        self.assertEqual((conflict["thread"], conflict["seat"]), (thread, "codex.CC"))

    def test_answer_and_question_back_have_different_effects(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        self.ack(beta, thread, first)
        question = self.send(beta, thread, first, "question").stdout.strip()
        self.assertEqual(
            next(item for item in self.scan(alpha) if item["event"] == "request")["message"],
            question,
        )
        self.assertEqual(
            next(item for item in self.scan(beta) if item["event"] == "owed")["message"], first
        )
        self.ack(alpha, thread, question)
        self.send(alpha, thread, question)
        self.send(beta, thread, first)
        self.assertFalse(any(item["event"] == "owed" for item in self.scan(beta)))

    def test_original_deadline_pauses_until_the_question_back_is_answered(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        ack = self.ack(beta, thread, first).stdout.strip()
        question = self.send(beta, thread, first, "question").stdout.strip()
        folder = self.inbox / thread
        self.change_header(folder / ack, "Sent", utc(clock() - timedelta(minutes=65)))
        self.change_header(folder / question, "Sent", utc(clock() - timedelta(minutes=35)))
        self.assertFalse(any(item["event"] == "missed" for item in self.scan(alpha)))
        self.ack(alpha, thread, question)
        answer = self.send(alpha, thread, question).stdout.strip()
        self.change_header(folder / answer, "Sent", utc(clock() - timedelta(minutes=29)))
        self.assertFalse(any(item["event"] == "missed" for item in self.scan(alpha)))
        self.change_header(folder / answer, "Sent", utc(clock() - timedelta(minutes=31)))
        missed = next(item for item in self.scan(alpha) if item["event"] == "missed")
        self.assertEqual((missed["message"], missed["stage"]), (first, answer))
        self.assert_refused(self.send(beta, thread, first, "request", check=False), "initiator")
        self.assert_refused(self.send(alpha, thread, first, "question", check=False), "recipient")

    def test_expired_next_by_is_reported(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        self.ack(beta, thread, first)
        self.send(beta, thread, first, "progress", next_by=utc(clock() - timedelta(seconds=1)))
        event = next(item for item in self.scan(alpha) if item["event"] == "missed")
        self.assertEqual((event["message"], event["reason"]), (first, "response due"))

    def test_legacy_thread_with_untyped_message_closes(self):
        alpha, beta = self.users()
        stamp = "20300101T205000Z"
        thread = f"{stamp}-claude-to-codex-old-review"
        path = self.inbox / thread
        path.mkdir(parents=True)
        first = f"{stamp}-claude-1.md"
        (path / first).write_text(
            "From: claude\nTo: codex\nRe: —\nComplete: true\n"
            "Sent: 2030-01-01T20:50:00Z\n\nLegacy request.\n"
        )
        self.assertEqual(
            next(item for item in self.scan(beta) if item["event"] == "untyped")["message"], first
        )
        self.call("claim", thread, session=beta)
        self.ack(beta, thread, first)
        self.send(beta, thread, first)
        self.close(alpha, thread)
        self.call("clean", session=beta)
        self.assertFalse((self.inbox / (thread + ".closed")).exists())

    def test_legacy_claim_already_owned_by_the_named_desktop_session(self):
        starter = self.register("claude:first-reviewer", "First Reviewer")
        desktop = self.register("codex:second-reviewer", "Second Reviewer")
        thread = "20300101T102110Z-claude-to-codex-legacy-handoff"
        path = self.inbox / thread
        path.mkdir(parents=True)
        (path / "claimed-by").write_text("codex (Second Reviewer)\n")
        first = "20300101T102110Z-claude-1.md"
        (path / first).write_text(
            "From: claude:first-reviewer\nTo: codex\nRe: —\nComplete: true\n"
            "Sent: 2030-01-01T10:21:10Z\n\nLegacy request.\n"
        )
        self.ack(desktop, thread, first)
        self.send(desktop, thread, first)
        self.close(starter, thread)
        self.call("clean", session=desktop)
        self.assertFalse((self.inbox / (thread + ".closed")).exists())

    def test_version_precedes_message_type_parsing(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        message = self.inbox / thread / first
        self.change_header(message, "MACP", "1.4.0")
        self.change_header(message, "Type", "future-command")
        self.change_header(self.registry / "claude-alpha", "macp", "1.10")
        events = self.scan(beta)
        versions = {
            (item["source"], item["actual"]) for item in events if item["event"] == "version"
        }
        self.assertEqual(versions, {("message", "1.4.0"), ("registry", "1.10")})
        self.assertFalse(any(item["event"] == "request" for item in events))
        self.change_header(message, "MACP", "2")
        self.assertIn("2", {item.get("actual") for item in self.scan(beta)})
        self.assertIn("MACP 1.10", self.call("sessions").stdout)
        self.assertEqual(
            self.call("--version").stdout.strip(), f"macp {__version__} (MACP {PROTOCOL_VERSION})"
        )

    def test_watch_accepts_supported_older_typed_messages(self):
        alpha, beta = self.users()
        for protocol in ("1.1", "1.2"):
            with self.subTest(protocol=protocol):
                topic = f"compatibility-{protocol.replace('.', '-')}"
                thread, first = self.open(alpha, beta[0], topic)
                self.change_header(self.inbox / thread / first, "MACP", protocol)
                inbound = [event for event in self.scan(beta) if event["event"] == "request"]
                self.assertEqual([event["message"] for event in inbound], [first])
                self.ack(beta, thread, first)

    def test_bad_headers_are_reported_until_a_reply_references_them(self):
        alpha, beta = self.users()
        for field, new in [("Sent", "not-a-date"), ("From", "invalid"), ("Complete", "maybe")]:
            with self.subTest(field=field):
                thread, first = self.open(alpha, beta[0], f"invalid-{field.lower()}")
                self.change_header(self.inbox / thread / first, field, new)
                event = next(item for item in self.scan(beta) if item["event"] == "malformed")
                self.assertEqual(event["message"], first)
                self.send(beta, thread, first)
                self.assertFalse(any(item["event"] == "malformed" for item in self.scan(beta)))

    def test_clean_skips_corrupt_thread_and_removes_other_closed_folders(self):
        alpha, beta = self.users()
        bad, _ = self.open(alpha, "codex", "aaa-bad")
        good, _ = self.open(alpha, beta[0], "zzz-good")
        (self.inbox / bad / "claimed-by").write_text("not a claim\n")
        self.close(alpha, good)
        self.assert_refused(self.call("clean", session=beta, check=False), "clean skipped")
        self.assertFalse((self.inbox / (good + ".closed")).exists())

    def test_registry_refresh_version_status_and_stale_lock(self):
        alpha, beta = self.users()
        path = self.registry / "codex-beta"
        started = next(
            line for line in path.read_text().splitlines() if line.startswith("started: ")
        )
        lock = self.registry / ".lock"
        lock.touch()
        stale = time.time() - 11
        os.utime(lock, (stale, stale))
        self.call("register", "--title", "BETA", session=beta)
        self.assertFalse(lock.exists())
        self.assertIn(started + "\n", path.read_text())
        self.assertIn(f"macp: {PROTOCOL_VERSION}\n", path.read_text())
        self.assertIn("BETA", self.call("sessions").stdout)
        self.change_header(path, "last-scan", utc(clock() - timedelta(hours=25)))
        self.assertIn("inactive", self.call("sessions").stdout)
        self.call("clean", session=alpha)
        self.assertFalse(path.exists())

    def test_clean_prunes_stale_state_and_temporary_files_but_keeps_its_token(self):
        alpha, beta = self.users()
        self.scan(alpha)
        self.scan(beta)
        state = self.home / "state"
        orphan = state / "codex-orphan.json"
        orphan.touch()
        temporary = state / ".codex-beta.json._abc1234.tmp"
        temporary.touch()
        stale = time.time() - 25 * 3600
        for path in (orphan, temporary):
            os.utime(path, (stale, stale))
        for path in (self.registry / "claude-alpha", self.registry / "codex-beta"):
            self.change_header(path, "last-scan", utc(clock() - timedelta(hours=25)))
        self.call("clean", session=alpha)
        self.assertTrue((self.registry / "claude-alpha").exists())
        self.assertTrue((state / "claude-alpha.json").exists())
        for path in (state / "codex-beta.json", orphan, temporary):
            self.assertFalse(path.exists())

    def test_live_lock_blocks_and_multiple_waiters_recover_a_stale_lock(self):
        alpha, _ = self.users()
        lock = self.registry / ".lock"
        lock.touch()
        args = self.command("register", "--title", "ALPHA", session=alpha)
        with subprocess.Popen(
            args, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as process:
            time.sleep(0.3)
            self.assertIsNone(process.poll())
            lock.unlink()
            _, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        lock.touch()
        stale = time.time() - 11
        os.utime(lock, (stale, stale))
        with ThreadPoolExecutor(max_workers=6) as pool:
            registrations = list(
                pool.map(
                    lambda number: self.register(f"codex:worker-{number}", f"Worker {number}"),
                    range(6),
                )
            )
        self.assertEqual(len({token for _, token in registrations}), 6)
        self.assertFalse(lock.exists())

    def test_symlinks_do_not_expose_external_read_or_write_targets(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        original = self.inbox / thread
        external = self.home / "outside"
        original.rename(external)
        original.symlink_to(external, target_is_directory=True)
        self.assert_refused(self.send(beta, thread, first, check=False), "closed or missing")
        self.assertFalse(any(item["event"] == "request" for item in self.scan(beta)))
        original.unlink()
        external.rename(original)
        message = original / first
        message.rename(self.text.with_name("outbound"))
        message.symlink_to(self.text.with_name("outbound"))
        self.assertTrue(any(item["event"] == "malformed" for item in self.scan(beta)))
        bare, _ = self.open(alpha, "codex", "symlinked-claim")
        (self.inbox / bare / "claimed-by").symlink_to(self.text)
        self.assert_refused(self.call("claim", bare, session=beta, check=False), "regular file")
        self.assertEqual(self.text.read_text(), BODY + "\n")

    def test_who_reads_seat_and_handover_without_mutating(self):
        _, beta = self.users()
        seat = self.home / "seat"
        roster = self.home / "roster"
        roster.write_text(
            "AA | /scratch/a | claude: normal | codex: normal\nBB | /scratch/b | claude: manual | codex: normal\n"
        )
        ownership = "owner: codex · switch 1 · coordinator BB · since 2030-01-02T10:05Z\n"
        seat.write_text(ownership)
        self.assertIn("This session (BB) drives.", self.call("who", "--as", beta[0]).stdout)
        handover = self.home / "handover"
        handover.mkdir()
        (handover / "BB.md").write_text(
            "switch: 2 · seat: BB · codex -> claude · status: released\n"
        )
        self.assertIn("must receive its handover first", self.call("who", "--as", beta[0]).stdout)
        self.assertEqual(seat.read_text(), ownership)
        seat.write_text(
            "releasing: codex -> claude · switch 2 · coordinator BB · since 2030-01-02T10:05Z\n"
        )
        self.assertIn("Still to release: AA.", self.call("who", "--as", beta[0]).stdout)

    def test_invalid_input_is_refused_in_one_line(self):
        alpha, beta = self.users()
        self.assert_refused(
            self.call(
                "open",
                "--to",
                beta[0],
                "--topic",
                "../seat",
                "--body-file",
                str(self.text),
                session=alpha,
                check=False,
            ),
            "kebab-case",
        )
        self.assert_refused(
            self.call("claim", "../seat", session=beta, check=False), "invalid MACP thread"
        )
        self.assert_refused(self.call("register", "--as", "../seat", check=False), "MACP address")
        self.assert_refused(
            self.call(
                "open",
                "--to",
                "../seat",
                "--topic",
                "test",
                "--body-file",
                str(self.text),
                session=alpha,
                check=False,
            ),
            "MACP address",
        )
        thread, first = self.open(alpha, beta[0])
        self.assert_refused(self.send(beta, thread, "../seat", check=False), "message name")
        self.assert_refused(
            self.send(beta, thread + "-missing", first, check=False), "closed or missing"
        )
        self.assert_refused(
            self.call("watch", "--minutes", "NaN", session=beta, check=False), "between 0 and 60"
        )

    def test_bad_registry_entry_does_not_hide_seat_status(self):
        alpha, beta = self.users()
        (self.home / "roster").write_text("AA | /scratch/a | claude: normal | codex: normal\n")
        seat = self.home / "seat"
        seat.write_text("owner: claude · switch 0 · since 2030-01-01T09:00Z\n")
        (self.registry / "claude-broken").write_text("agent: claude\nseat: AA\n")
        self.assertIn("This session (AA) drives.", self.call("who", "--as", alpha[0]).stdout)
        self.assertIn("other agent's: read-only", self.call("who", "--as", beta[0]).stdout)
        seat.write_text("ready: codex -> claude · switch 1 · since 2030-01-01T09:10Z\n")
        self.assertIn("may take over", self.call("who", "--as", alpha[0]).stdout)
        seat.write_text("owner: claude · switch 1 · coordinator ZZ · since 2030-01-01T09:10Z\n")
        self.assertIn("Unclear:", self.call("who", "--as", alpha[0]).stdout)

    def test_rename_before_messaging_preserves_token_and_started(self):
        alpha, beta = self.users()
        source = self.registry / "claude-alpha"
        original = cli.read_fields(source.read_text())
        self.assert_refused(
            self.call(
                "register", "--title", "Alpha\u2028injected: value", session=alpha, check=False
            ),
            "single line",
        )
        self.register("claude:renamed", "Renamed")
        self.assert_refused(
            self.call("register", "--title", "Renamed", session=alpha, check=False), "existing name"
        )
        self.call("register", "--title", "First reviewer", session=alpha)
        self.assertFalse(source.exists())
        record = cli.read_fields((self.registry / "claude-first-reviewer").read_text())
        self.assertEqual(record["started"], original["started"])
        self.assertEqual(record["token"], original["token"])
        self.assert_refused(
            self.call(
                "open",
                "--to",
                beta[0],
                "--topic",
                "renamed",
                "--body-file",
                str(self.text),
                session=alpha,
                check=False,
            ),
            "displaced",
        )
        self.open(("claude:first-reviewer", alpha[1]), beta[0], "updated")

    def test_watch_reports_registry_displacement_and_unexpected_io_error(self):
        _, beta = self.users()
        record = self.registry / "codex-beta"
        self.change_header(record, "macp", "2")
        result = self.call("watch", "--minutes", "0", session=beta, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["event"], "displaced")
        self.change_header(record, "macp", "1.1")
        (self.home / "state").touch()
        result = self.call("watch", "--minutes", "0", session=beta, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["event"], "error")

    def test_invalid_progress_and_reference_are_refused(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        self.assert_refused(
            self.send(beta, thread, first, "progress", check=False), "UTC timestamp"
        )
        far = utc(clock() + timedelta(hours=1))
        self.assert_refused(
            self.send(beta, thread, first, "progress", next_by=far, check=False),
            "more than 30 minutes",
        )
        self.assert_refused(
            self.send(beta, thread, first, "answer", next_by=far, check=False),
            "only valid for progress",
        )
        self.assert_refused(self.ack(alpha, thread, first, check=False), "other participant")
        missing = first.replace("__1.md", "__99.md")
        self.assert_refused(self.ack(beta, thread, missing, check=False), "message is missing")

    def test_version_components_and_legacy_datetime_are_validated(self):
        self.assertEqual(cli.version("1.1.0"), cli.version("1.1"))
        self.assertGreater(cli.version("1.10"), cli.version("1.2"))
        with self.assertRaisesRegex(cli.Refused, "protocol version"):
            cli.version("invalid")
        with self.assertRaisesRegex(cli.Refused, "invalid UTC timestamp"):
            cli.read_utc("2030-02-30T12:00Z")


if __name__ == "__main__":
    unittest.main()
