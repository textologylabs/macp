"""MACP messaging and registry CLI tests. Every case uses a temporary MACP_HOME."""

import hashlib
import json
import os
import queue
import re
import secrets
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
        self.text = self.home / "body.txt"
        self.text.write_text(BODY + "\n")
        self.close_text = self.home / "close.txt"
        self.close_text.write_text(CLOSE + "\n")

    def call(self, *args, session=None, check=True):
        result = subprocess.run(
            self.command(*args, session=session),
            env=self.env,
            cwd=self.home,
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

    def register(self, label, title, *, test_only=False):
        agent = label.split(":", 1)[0]
        extra = ["--test-only"] if test_only else []
        issued = json.loads(
            self.call("register", "--as", agent, "--title", title, "--json", *extra).stdout
        )
        self.assertRegex(issued["address"], rf"^{agent}:[a-f0-9]{{32}}$")
        self.assertRegex(issued["token"], r"^[a-f0-9]{32}$")
        return issued["address"], issued["token"]

    def registration_path(self, session):
        return self.registry / "2.1" / (session[0].replace(":", "-", 1) + ".json")

    def watch_path(self, session):
        return self.home / "state" / "2.1" / self.registration_path(session).name

    def change_registration(self, session, **fields):
        path = self.registration_path(session)
        record = json.loads(path.read_text())
        record.update(fields)
        path.write_text(json.dumps(record) + "\n")

    def rotate_fixture_generation(self, session):
        token = secrets.token_hex(16)
        start = utc(clock())
        self.change_registration(
            session,
            token=token,
            generation=hashlib.sha256(token.encode()).hexdigest(),
            liveness="1",
            started=start,
            **{"last-scan": start},
        )
        return session[0], token

    def users(self):
        return self.register("claude:alpha", "Alpha"), self.register("codex:beta", "Beta")

    def open(self, origin, target, topic="protocol-review"):
        name = self.call(
            "open",
            "--global",
            "--to",
            target,
            "--topic",
            topic,
            "--body-file",
            str(self.text),
            session=origin,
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

    def assert_refused(self, result, *reasons):
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(reason in result.stderr for reason in reasons), result.stderr)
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
        state = self.watch_path(beta)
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
        evidence = (self.inbox / thread / "claimed-by").read_text().strip()
        winner_fingerprint = hashlib.sha256(winner[1].encode()).hexdigest()
        loser_fingerprint = hashlib.sha256(loser[1].encode()).hexdigest()
        self.assertTrue(evidence.startswith(f"{winner[0]} {winner_fingerprint} "))
        self.assertNotIn(winner[1], evidence)
        winner_evidence = hashlib.sha256((evidence + "\n").encode()).hexdigest()
        self.assert_refused(self.ack(loser, thread, first, check=False), "participant")
        self.assert_refused(
            self.call(
                "release-claim", thread, "--expect", winner_evidence, session=alpha, check=False
            ),
            "confirmation",
        )
        self.assert_refused(
            self.call(
                "release-claim",
                thread,
                "--expect",
                loser_fingerprint,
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
                winner_evidence,
                "--operator-confirmed",
                session=winner,
                check=False,
            ),
            "initiator",
        )
        self.call(
            "release-claim",
            thread,
            "--expect",
            winner_evidence,
            "--operator-confirmed",
            session=alpha,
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
from datetime import datetime
address, token, thread, reference, body, finished_at = sys.argv[1:]
cli.now = lambda: datetime.fromisoformat(finished_at)
for args in [
    ["ack", thread, "--re", reference, "--text", "review the protocol"],
    ["send", thread, "--re", reference, "--type", "answer", "--body-file", body],
]:
    sys.argv = ["macp", *args, "--as", address, "--token", token]
    assert cli.main() == 0
"""
        finished_at = clock()
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                driver,
                *beta,
                thread,
                first,
                str(self.text),
                finished_at.isoformat(),
            ],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        names = result.stdout.splitlines()
        stamp = finished_at.strftime("%Y%m%dT%H%M%SZ")
        self.assertEqual(names, [f"{stamp}__{beta[0]}__1.md", f"{stamp}__{beta[0]}__2.md"])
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
                f"{beta[0]}__1.md",
                f"{alpha[0]}__2.md",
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
        newer = self.rotate_fixture_generation(beta)
        self.assertNotEqual(beta[1], newer[1])
        self.event_of(events, "displaced")
        self.assertEqual(process.wait(timeout=3), 1)
        self.assert_refused(self.ack(beta, bare, bare_first, check=False), "displaced")
        self.assert_refused(self.ack(newer, bare, bare_first, check=False), "participant")
        self.assertTrue(any(item["event"] == "owed" for item in self.scan(newer)))
        self.send(newer, named, first)

    def test_named_recipients_are_independent_of_same_agent_registrations(self):
        alpha, beta = self.users()
        stranger = self.register("codex:stranger", "Stranger")
        thread, first = self.open(alpha, beta[0])
        self.assert_refused(self.ack(stranger, thread, first, check=False), "participant")
        self.assert_refused(self.close(beta, thread, check=False), "initiator")
        self.assertFalse(any(item["event"] == "request" for item in self.scan(stranger)))
        self.assertEqual(
            next(item for item in self.scan(beta) if item["event"] == "request")["message"], first
        )
        self.ack(beta, thread, first)
        answer = self.send(beta, thread, first).stdout.strip()
        self.assertIn(f"From: {beta[0]}\n", (self.inbox / thread / answer).read_text())

    def test_seat_addresses_are_refused_for_new_routes(self):
        alpha, _ = self.users()
        result = self.call(
            "open",
            "--global",
            "--to",
            "codex.BB",
            "--topic",
            "old-route",
            "--body-file",
            str(self.text),
            session=alpha,
            check=False,
        )
        self.assert_refused(result, "canonical MACP session ID")
        self.assertFalse(self.inbox.exists())

    def test_stored_seat_thread_remains_historical(self):
        alpha, beta = self.users()
        stamp = "20300101T102110Z"
        name = f"{stamp}__claude:alpha__codex.BB__historical"
        message = f"{stamp}__claude:alpha__1.md"
        thread = self.inbox / name
        thread.mkdir(parents=True)
        (thread / message).write_text(
            "MACP: 1.3\nFrom: claude:alpha\nTo: codex.BB\nRe: —\n"
            "Type: request\nComplete: true\nSent: 2030-01-01T10:21:10Z\n\nOld request.\n"
        )
        self.assertEqual(cli.Thread.at(thread).messages()[0].recipient, "codex.BB")
        self.assertFalse(any(item["event"] == "request" for item in self.scan(beta)))
        close = self.call(
            "close",
            name,
            "--operator-confirmed",
            "--body-file",
            str(self.close_text),
            session=alpha,
            check=False,
        )
        self.assert_refused(close, "historical", "initiator")
        self.assertTrue((thread / message).is_file())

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

    def test_legacy_untyped_thread_is_inert_and_preserved(self):
        alpha, beta = self.users()
        stamp = "20300101T205000Z"
        thread = f"{stamp}-claude-to-codex-old-review"
        path = self.inbox / (thread + ".closed")
        path.mkdir(parents=True)
        first = f"{stamp}-claude-1.md"
        historic = (
            "From: claude\nTo: codex\nRe: —\nComplete: true\n"
            "Sent: 2030-01-01T20:50:00Z\n\nLegacy request.\n"
        )
        (path / first).write_text(historic)
        self.assertFalse(any(item.get("thread") == path.name for item in self.scan(beta)))
        self.call("clean", session=alpha)
        self.assertEqual((path / first).read_text(), historic)
        self.assert_refused(self.ack(beta, thread, first, check=False), "closed", "historical")

    def test_legacy_bare_claim_does_not_bind_a_new_session_of_the_same_title(self):
        desktop = self.register("codex:second-reviewer", "Second Reviewer")
        thread = "20300101T102110Z-claude-to-codex-legacy-handoff"
        path = self.inbox / thread
        path.mkdir(parents=True)
        claim = path / "claimed-by"
        claim.write_text("codex (Second Reviewer)\n")
        first = "20300101T102110Z-claude-1.md"
        (path / first).write_text(
            "From: claude:first-reviewer\nTo: codex\nRe: —\nComplete: true\n"
            "Sent: 2030-01-01T10:21:10Z\n\nLegacy request.\n"
        )
        self.assert_refused(
            self.ack(desktop, thread, first, check=False), "historical", "legacy", "participant"
        )
        self.assertEqual(claim.read_text(), "codex (Second Reviewer)\n")
        self.assertFalse(any(item.get("thread") == thread for item in self.scan(desktop)))

    def test_version_precedes_message_type_parsing(self):
        alpha, beta = self.users()
        thread, first = self.open(alpha, beta[0])
        message = self.inbox / thread / first
        self.change_header(message, "MACP", "2.2.0")
        self.change_header(message, "Type", "future-command")
        self.change_registration(alpha, macp="2.10")
        events = self.scan(beta)
        versions = {
            (item["source"], item["actual"]) for item in events if item["event"] == "version"
        }
        self.assertEqual(versions, {("message", "2.2.0"), ("registry", "2.10")})
        self.assertFalse(any(item["event"] == "request" for item in events))
        self.change_header(message, "MACP", "3")
        self.assertIn("3", {item.get("actual") for item in self.scan(beta)})
        self.assertIn("MACP 2.10", self.call("sessions").stdout)
        self.assertEqual(
            self.call("--version").stdout.strip(), f"macp {__version__} (MACP {PROTOCOL_VERSION})"
        )

    def test_watch_leaves_historical_openings_inert_even_with_canonical_shaped_names(self):
        alpha, beta = self.users()
        for protocol in ("1.1", "1.2", "1.3", "2.0"):
            with self.subTest(protocol=protocol):
                thread, first = self.open(alpha, beta[0], f"protocol-{protocol.replace('.', '-')}")
                message = self.inbox / thread / first
                self.change_header(message, "MACP", protocol)
                historical = message.read_bytes()
                self.assertFalse(any(item.get("thread") == thread for item in self.scan(beta)))
                self.assert_refused(
                    self.ack(beta, thread, first, check=False),
                    "historical",
                    "participant",
                    "2.1 opening",
                )
                self.assertEqual(message.read_bytes(), historical)

    def test_bad_opening_headers_are_diagnosed_and_remain_read_only(self):
        alpha, beta = self.users()
        for field, new in [("Sent", "not-a-date"), ("From", "invalid"), ("Complete", "maybe")]:
            with self.subTest(field=field):
                thread, first = self.open(alpha, beta[0], f"invalid-{field.lower()}")
                self.change_header(self.inbox / thread / first, field, new)
                event = next(item for item in self.scan(beta) if item["event"] == "malformed")
                self.assertEqual(event["message"], first)
                self.assert_refused(
                    self.send(beta, thread, first, check=False), "malformed", "opening", "invalid"
                )
                self.assertEqual(
                    list((self.inbox / thread).glob("*.md")), [self.inbox / thread / first]
                )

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
        path = self.registration_path(beta)
        started = json.loads(path.read_text())["started"]
        lock = self.registry / ".lock"
        lock.touch()
        stale = time.time() - 11
        os.utime(lock, (stale, stale))
        self.call("register", "--title", "BETA", session=beta)
        self.assertFalse(lock.exists())
        refreshed = json.loads(path.read_text())
        self.assertEqual(refreshed["started"], started)
        self.assertEqual(refreshed["macp"], PROTOCOL_VERSION)
        self.assertIn("BETA", self.call("sessions").stdout)
        old = utc(clock() - timedelta(hours=25))
        self.change_registration(beta, started=old, **{"last-scan": old})
        self.assertIn("idle", self.call("sessions").stdout.lower())
        self.call("clean", session=alpha)
        self.assertTrue(path.exists())
        self.assertIn("idle", self.call("sessions").stdout.lower())

    def test_clean_prunes_stale_state_and_temporary_files_but_keeps_its_token(self):
        alpha, beta = self.users()
        self.scan(alpha)
        self.scan(beta)
        state = self.home / "state" / "2.1"
        orphan = state / ("codex-" + "f" * 32 + ".json")
        orphan.touch()
        temporary = state / f".{self.watch_path(beta).name}._abc1234.tmp"
        temporary.touch()
        stale = time.time() - 25 * 3600
        for path in (orphan, temporary):
            os.utime(path, (stale, stale))
        old = utc(clock() - timedelta(hours=25))
        self.change_registration(beta, started=old, **{"last-scan": old})
        self.call("clean", session=alpha)
        self.assertTrue(self.registration_path(alpha).exists())
        self.assertTrue(self.watch_path(alpha).exists())
        self.assertTrue(self.watch_path(beta).is_file())
        for path in (orphan, temporary):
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
        self.assertTrue(any(item["event"] in {"malformed", "error"} for item in self.scan(beta)))
        bare, _ = self.open(alpha, "codex", "symlinked-claim")
        (self.inbox / bare / "claimed-by").symlink_to(self.text)
        self.assert_refused(self.call("claim", bare, session=beta, check=False), "regular file")
        self.assertEqual(self.text.read_text(), BODY + "\n")

    def test_who_reports_active_agent_outside_a_repository(self):
        _, beta = self.users()
        configured = self.call(
            "active",
            "set",
            "--agent",
            "codex",
            "--expect-revision",
            "0",
            "--operator-confirmed",
            session=beta,
        )
        self.assertEqual(json.loads(configured.stdout)["active_agent"], "codex")
        before = (self.home / "active-agent.json").read_bytes()
        output = self.call("who", "--as", beta[0]).stdout.lower()
        self.assertIn("active", output)
        self.assertIn("codex", output)
        self.assertEqual((self.home / "active-agent.json").read_bytes(), before)
        self.assertFalse((self.home / "projects").exists())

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
        self.assert_refused(
            self.call("register", "--as", "../seat", check=False), "canonical MACP session ID"
        )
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
            "canonical MACP session ID",
        )
        thread, first = self.open(alpha, beta[0])
        self.assert_refused(self.send(beta, thread, "../seat", check=False), "message name")
        self.assert_refused(
            self.send(beta, thread + "-missing", first, check=False), "closed or missing"
        )
        self.assert_refused(
            self.call("watch", "--minutes", "NaN", session=beta, check=False), "between 0 and 60"
        )

    def test_bad_unrelated_registry_entry_does_not_hide_active_status(self):
        alpha, _ = self.users()
        self.call(
            "active",
            "set",
            "--agent",
            "claude",
            "--expect-revision",
            "0",
            "--operator-confirmed",
            session=alpha,
        )
        (self.registry / "2.1" / ("codex-" + "f" * 32 + ".json")).write_text("{broken")
        status = json.loads(self.call("active", "status", "--json").stdout)
        self.assertEqual(status["active_agent"], "claude")
        self.assertEqual(status["revision"], 1)

    def test_rename_before_messaging_preserves_id_token_and_started(self):
        alpha, beta = self.users()
        source = self.registration_path(alpha)
        original = json.loads(source.read_text())
        self.assert_refused(
            self.call(
                "register", "--title", "Alpha\u2028injected: value", session=alpha, check=False
            ),
            "single line",
            "control",
        )
        other = self.register("claude:renamed", "Renamed")
        self.call("register", "--title", "Renamed", session=alpha)
        ambiguous = self.call(
            "open",
            "--global",
            "--to-title",
            "RENAMED",
            "--to-agent",
            "claude",
            "--topic",
            "ambiguous-title",
            "--body-file",
            str(self.text),
            session=beta,
            check=False,
        )
        self.assert_refused(ambiguous, "ambiguous", "multiple")
        self.assertIn(alpha[0], ambiguous.stderr)
        self.assertIn(other[0], ambiguous.stderr)
        self.call("register", "--title", "First reviewer", session=alpha)
        record = json.loads(source.read_text())
        self.assertEqual(record["started"], original["started"])
        self.assertEqual(record["token"], original["token"])
        self.assertEqual(record["address"], alpha[0])
        self.open(alpha, beta[0], "updated")

    def test_watch_reports_registry_displacement_and_unexpected_io_error(self):
        _, beta = self.users()
        self.change_registration(beta, macp="3")
        result = self.call("watch", "--minutes", "0", session=beta, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["event"], "displaced")
        self.change_registration(beta, macp=PROTOCOL_VERSION)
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
