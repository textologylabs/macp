"""MACP 1.2 command contracts in isolated runtime homes."""

import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest

CLI = [sys.executable, "-m", "macp.cli"]
INITIAL_SEAT = "owner: claude · switch 0 · since 2020-01-01T09:00:00Z\n"
BODY = b"Scratch branch main is clean.\n"
CARRIED = "Keep punctuation · exactly.\r\nDo not add a newline.".encode()
ABORT_REASON = "The scratch switch is quiet. Restore the previous owner.\n"
ACTOR_CLAUDE = "claude:alpha"
ACTOR_CODEX = "codex:alpha"
CRASH_CODE = 91
CRASH_DRIVER = """
import os
import sys
from macp import cli, switches

point = sys.argv.pop(1)

def checkpoint(label):
    if label == point:
        os._exit(91)

switches._checkpoint = checkpoint
sys.exit(cli.main())
"""


@dataclass(frozen=True)
class Registration:
    address: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Run:
    code: int
    out: str
    err: str

    def success(self):
        assert self.code == 0, self.err or self.out
        return self.out

    def refusal(self, *diagnostics):
        assert self.code != 0, (self.out, self.err)
        response = (self.err + self.out).lower()
        if diagnostics:
            assert any(word.lower() in response for word in diagnostics), response
        assert "traceback" not in response


def canonical(moment):
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def earlier(seconds=10):
    return canonical(datetime.now(timezone.utc) - timedelta(seconds=seconds))


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


class Runtime:
    def __init__(self, home):
        self.home = home
        self.repo = home / "project"
        self.repo.mkdir()
        self.inputs = home / "inputs"
        self.inputs.mkdir()
        self.handover = home / "handover"
        self.handover.mkdir()
        self.seat = home / "seat"
        self.seat.write_text(INITIAL_SEAT)
        self.roster = home / "roster"
        self.roster.write_text(
            f"ALPHA | {self.repo} | claude: normal | codex: normal\n"
            f"BETA | {self.repo} | claude: normal | codex: normal\n"
        )
        self.body = self.file("body.md", BODY)
        self.carried = self.file("carried.md", CARRIED)
        self.reason = self.file("reason.txt", ABORT_REASON.encode())
        self.claude = self.register(ACTOR_CLAUDE)
        self.codex = self.register(ACTOR_CODEX)

    def file(self, name, data):
        path = self.inputs / name
        path.write_bytes(data)
        return path

    def json_file(self, name, data):
        return self.file(name, json.dumps(data).encode())

    def invoke(self, *args, actor=None, crash=None):
        command = CLI if crash is None else [sys.executable, "-c", CRASH_DRIVER, crash]
        options = ["--as", actor.address, "--token", actor.token] if actor else []
        try:
            result = subprocess.run(
                [*command, *(str(arg) for arg in args), *options],
                env={**os.environ, "MACP_HOME": str(self.home)},
                text=True,
                capture_output=True,
                timeout=16,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"Timed out in isolated MACP command {args[0]}", pytrace=False)
        if crash is not None and result.returncode == CRASH_CODE:
            # The crashed subprocess has exited and released its kernel lock.
            # Age its orphan marker so every injected crash need not sleep ten seconds.
            marker = self.home / "agent-sessions" / ".lock"
            stale = time.time() - 30
            if marker.exists():
                os.utime(marker, (stale, stale))
        out, err = result.stdout, result.stderr
        if actor:
            if actor.token in out or actor.token in err:
                pytest.fail("The CLI exposed a registration token", pytrace=False)
        return Run(result.returncode, out, err)

    def register(self, address, seat="ALPHA", test_only=False):
        label = address.split(":", 1)[1].replace("-", " ")
        flags = ("--test-only",) if test_only else ()
        token = self.invoke(
            "register",
            "--as",
            address,
            "--title",
            label,
            "--seat",
            seat,
            "--project",
            self.repo,
            *flags,
        ).success()
        return Registration(address, token.strip())

    def status(self):
        return json.loads(self.invoke("seat", "status", "--json").success())

    def mutate(self, actor, *args, revision=None, crash=None):
        if revision is None:
            revision = self.status()["revision"]
        return self.invoke(*args, "--expect-revision", revision, actor=actor, crash=crash)

    def release(self, actor=None, target="codex", coordinator="ALPHA", **options):
        return self.mutate(
            actor or self.claude,
            "seat",
            "release",
            "--to",
            target,
            "--coordinator",
            coordinator,
            "--operator-confirmed",
            **options,
        )

    def release_confirmed_inactive(self, actor, number, confirmation=None, **options):
        if confirmation is None:
            confirmation = earlier()
        return self.write(
            actor,
            "BETA",
            number,
            "--inactive-confirmed-at",
            confirmation,
            "--operator-confirmed",
            **options,
        )

    def write(self, actor, seat, number, *extra, body=None, **options):
        return self.mutate(
            actor,
            "handover",
            "write",
            seat,
            "--switch",
            number,
            "--body-file",
            body or self.body,
            *extra,
            **options,
        )

    def ready(self, actor, number, **options):
        return self.mutate(actor, "seat", "ready", "--switch", number, **options)

    def takeover(self, actor, number, **options):
        return self.mutate(
            actor,
            "seat",
            "take-over",
            "--switch",
            number,
            "--coordinator",
            "ALPHA",
            "--operator-confirmed",
            **options,
        )

    def receive(self, actor, seat, number, *extra, **options):
        return self.mutate(
            actor, "handover", "receive", seat, "--switch", number, *extra, **options
        )

    def abort(self, actor, number, **options):
        return self.mutate(
            actor,
            "switch",
            "abort",
            "--switch",
            number,
            "--reason-file",
            self.reason,
            "--operator-confirmed",
            **options,
        )

    def recover(self, actor, transaction):
        return self.invoke(
            "switch",
            "recover",
            "--transaction",
            transaction,
            "--operator-confirmed",
            actor=actor,
        )

    def complete_release(self, actor=None, target="codex", number=1):
        actor = actor or self.claude
        self.release(actor, target).success()
        self.write(actor, "ALPHA", number).success()
        self.release_confirmed_inactive(actor, number, body=self.carried).success()
        self.ready(actor, number).success()

    def receipt(self, number, seat):
        return self.home / "switches" / str(number) / "receipts" / f"{seat}.json"

    def change_registration_time(self, actor, instant):
        agent, name = actor.address.split(":", 1)
        path = self.home / "agent-sessions" / f"{agent}-{name}"
        lines = [
            f"{line.split(':', 1)[0]}: {instant}"
            if line.startswith(("last-scan:", "started:"))
            else line
            for line in path.read_text().splitlines()
        ]
        path.write_text("\n".join(lines) + "\n")

    def legacy_handover(self, number=0):
        record = (
            f"switch: {number} · seat: BETA · codex -> claude · status: released\n"
        ).encode() + CARRIED
        (self.handover / "BETA.md").write_bytes(record)
        return record

    def who(self, actor=None):
        flags = ["--as", actor.address] if actor else []
        return self.invoke("who", *flags).success()


@pytest.fixture
def runtime():
    with TemporaryDirectory(prefix="macp-switch-test-") as directory:
        yield Runtime(Path(directory).resolve())


def test_guarded_round_trip_preserves_unread_body_and_records_receipts(runtime):
    assert runtime.status()["revision"] == 0
    runtime.complete_release()
    before = runtime.status()
    assert before["switch"] == 1
    assert before["seat"].startswith("ready: claude -> codex")
    assert before["releases"] == {"ALPHA": "released", "BETA": "released"}
    assert (
        (runtime.handover / "ALPHA.md")
        .read_bytes()
        .startswith("switch: 1 · seat: ALPHA · claude -> codex · status: released\n".encode())
    )
    beta = runtime.handover / "BETA.md"
    original = beta.read_bytes()
    original_body = original.partition(b"\n")[2]
    assert original_body.endswith(CARRIED)
    runtime.takeover(runtime.codex, 1).success()
    assert "must receive" in runtime.who(runtime.codex)
    alpha_digest = digest((runtime.handover / "ALPHA.md").read_bytes())
    runtime.receive(runtime.codex, "ALPHA", 1).success()
    receipt = json.loads(runtime.receipt(1, "ALPHA").read_bytes())
    assert receipt["handover_sha256"] == alpha_digest
    assert receipt["entries"] == []
    assert not (runtime.handover / "ALPHA.md").exists()
    assert beta.read_bytes() == original
    assert "drives" in runtime.who(runtime.codex)

    runtime.release(runtime.codex, target="claude").success()
    runtime.write(runtime.codex, "ALPHA", 2).success()
    runtime.release_confirmed_inactive(runtime.codex, 2).success()
    marker = b"## Unread from switch 1 (claude -> codex)\n"
    assert beta.read_bytes().partition(marker)[2] == original_body
    runtime.ready(runtime.codex, 2).success()
    runtime.takeover(runtime.claude, 2).success()
    runtime.receive(runtime.claude, "ALPHA", 2).success()
    assert runtime.receipt(2, "ALPHA").is_file()
    assert beta.read_bytes().partition(marker)[2] == original_body
    assert runtime.status()["seat"].startswith("owner: claude · switch 2")
    assert runtime.status()["revision"] > before["revision"]


def test_release_rejects_wrong_role_revision_destination_and_missing_confirmation(runtime):
    observers = [
        runtime.codex,
        Registration("claude:alpha", "not-the-registered-token"),
        Registration("claude.ALPHA", runtime.claude.token),
        runtime.register("claude:beta", "BETA"),
        runtime.register("claude:observer", test_only=True),
    ]
    before = runtime.seat.read_bytes()
    for observer in observers:
        runtime.release(observer).refusal()
    runtime.release(target="claude").refusal("agent", "direction", "destination")
    runtime.release(revision=99).refusal("revision")
    runtime.mutate(
        runtime.claude, "seat", "release", "--to", "codex", "--coordinator", "ALPHA"
    ).refusal("confirm")
    assert runtime.seat.read_bytes() == before
    assert runtime.status()["revision"] == 0


def test_releasing_refuses_stale_wrong_phase_unreleased_and_unauthorized_actors(runtime):
    runtime.ready(runtime.claude, 1).refusal()
    runtime.takeover(runtime.codex, 1).refusal()
    runtime.release().success()
    before = runtime.status()
    runtime.release().refusal()
    runtime.ready(runtime.claude, 2).refusal()
    runtime.ready(runtime.codex, 1).refusal()
    runtime.takeover(runtime.codex, 1).refusal()
    runtime.write(runtime.codex, "ALPHA", 1).refusal()
    runtime.write(runtime.claude, "BETA", 1).refusal()
    runtime.write(runtime.claude, "NOSEAT", 1).refusal()
    runtime.write(runtime.claude, "ALPHA", 1, revision=0).refusal("revision")
    runtime.write(runtime.claude, "ALPHA", 2).refusal()
    runtime.invoke("handover", "check", "BETA").refusal("beta", "missing")
    runtime.ready(runtime.claude, 1).refusal("release", "missing")
    assert runtime.status() == before
    assert not tuple(runtime.handover.glob("*.md"))


def test_rejects_different_duplicate_bad_body_plan_and_confirmation(runtime):
    runtime.release().success()
    alpha = runtime.handover / "ALPHA.md"
    runtime.write(runtime.claude, "ALPHA", 1, body=runtime.file("empty", b"")).refusal()
    runtime.write(runtime.claude, "ALPHA", 1, body=runtime.file("invalid", b"\xff")).refusal()
    broken_plan = runtime.json_file("plan.json", {"destination": "no-array"})
    runtime.write(runtime.claude, "ALPHA", 1, "--filing-plan", broken_plan).refusal()
    runtime.release_confirmed_inactive(runtime.claude, 1, "2031-04-31T00:00:00Z").refusal()
    runtime.release_confirmed_inactive(runtime.claude, 1, "2030-01-01T00:00:00Z note").refusal()
    future = canonical(datetime.now(timezone.utc) + timedelta(days=3))
    runtime.release_confirmed_inactive(runtime.claude, 1, future).refusal()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    original = alpha.read_bytes()
    runtime.write(runtime.claude, "ALPHA", 1, body=runtime.carried).refusal()
    assert alpha.read_bytes() == original


@pytest.mark.parametrize(
    "header",
    [
        "switch: 2 · seat: BETA · claude -> codex · status: released",
        "switch: 1 · seat: ALPHA · claude -> codex · status: released",
        "switch: 1 · seat: BETA · codex -> claude · status: released",
        "switch: 1 · seat: BETA · claude -> codex · status: no live session, confirmed by the operator at 2030-05-01T00:00:00Z fixture",
    ],
)
def test_malformed_handover_cannot_reach_ready(runtime, header):
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    beta = runtime.handover / "BETA.md"
    damaged = header.encode() + b"\n" + BODY
    beta.write_bytes(damaged)
    runtime.invoke("handover", "check").refusal("beta", "handover")
    runtime.ready(runtime.claude, 1).refusal("beta", "handover")
    assert beta.read_bytes() == damaged
    assert runtime.status()["seat"].startswith("releasing: claude -> codex")


def test_takeover_rechecks_ready_handover_and_preserves_tampering_in_abort(runtime):
    runtime.complete_release()
    alpha = runtime.handover / "ALPHA.md"
    damaged = alpha.read_bytes() + b"edited after ready\n"
    alpha.write_bytes(damaged)
    runtime.takeover(runtime.codex, 1).refusal("alpha", "handover")
    assert runtime.status()["seat"].startswith("ready:")
    runtime.abort(runtime.claude, 1).success()
    archive = runtime.home / "archive" / "switch-1-abort-1"
    assert (archive / "handover" / "ALPHA.md").read_bytes() == damaged


@pytest.mark.parametrize("phase", ["releasing", "ready"])
def test_abort_restores_preexisting_unread_bytes_and_never_reuses_switch(runtime, phase):
    baseline = runtime.legacy_handover()
    if phase == "ready":
        runtime.complete_release()
    else:
        runtime.release().success()
        runtime.release_confirmed_inactive(runtime.claude, 1).success()
    before = runtime.status()
    beta = runtime.handover / "BETA.md"
    archived = beta.read_bytes()
    runtime.abort(runtime.codex, 1).refusal()
    runtime.abort(runtime.claude, 2).refusal()
    runtime.abort(runtime.claude, 1).success()
    assert beta.read_bytes() == baseline
    assert not (runtime.handover / "ALPHA.md").exists()
    archive = runtime.home / "archive" / "switch-1-abort-1"
    assert (archive / "seat").read_text().strip() == before["seat"]
    assert (archive / "roster").read_bytes() == runtime.roster.read_bytes()
    assert (archive / "handover" / "BETA.md").read_bytes() == archived
    assert ABORT_REASON.strip() in (archive / "reason.txt").read_text()
    assert runtime.status()["seat"].startswith("owner: claude · switch 0")
    assert runtime.status()["revision"] == before["revision"] + 1
    runtime.release(revision=before["revision"]).refusal("revision")
    runtime.release().success()
    assert runtime.status()["switch"] == 2


def test_abort_and_takeover_race_only_one_can_commit(runtime):
    runtime.complete_release()
    revision = runtime.status()["revision"]
    ready = Barrier(2)

    def run(action):
        ready.wait(timeout=5)
        return action(revision=revision)

    with ThreadPoolExecutor(max_workers=2) as workers:
        abort = workers.submit(run, lambda **kw: runtime.abort(runtime.claude, 1, **kw))
        takeover = workers.submit(run, lambda **kw: runtime.takeover(runtime.codex, 1, **kw))
        result = [abort.result(timeout=20), takeover.result(timeout=20)]
    assert sum(item.code == 0 for item in result) == 1
    final = runtime.status()
    assert final["pending"] is None
    assert final["revision"] == revision + 1
    if result[0].code == 0:
        assert final["seat"].startswith("owner: claude")
        assert not list(runtime.handover.glob("*.md"))
    else:
        assert final["seat"].startswith("owner: codex")
        runtime.abort(runtime.claude, 1).refusal()


def test_roster_drift_is_detected_until_exact_bytes_restored(runtime):
    runtime.complete_release()
    before = runtime.status()
    frozen = runtime.roster.read_bytes()
    runtime.roster.write_bytes(frozen + b"# semantically identical but changed\n")
    runtime.invoke("handover", "check").refusal("roster")
    runtime.takeover(runtime.codex, 1).refusal("roster")
    runtime.abort(runtime.claude, 1).refusal("roster")
    assert "read-only" in runtime.who().lower()
    assert runtime.roster.read_bytes() != frozen
    runtime.roster.write_bytes(frozen)
    assert runtime.status()["revision"] == before["revision"]
    runtime.invoke("handover", "check").success()
    runtime.takeover(runtime.codex, 1).success()


@pytest.mark.parametrize("after_ready", [False, True])
@pytest.mark.parametrize("reactivation", ["scan", "replacement"])
def test_stale_inactive_registration_allowed_until_activity_resumes(
    runtime, after_ready, reactivation
):
    beta = runtime.register("claude:beta", "BETA")
    runtime.change_registration_time(beta, earlier(120))
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1, earlier(30)).success()
    runtime.invoke("handover", "check", "BETA").success()
    if after_ready:
        runtime.ready(runtime.claude, 1).success()
    if reactivation == "scan":
        runtime.invoke("watch", "--minutes", "0", actor=beta).success()
    else:
        runtime.register("claude:replacement", "BETA")
    runtime.invoke("handover", "check", "BETA").refusal("beta", "registration", "scan")
    if after_ready:
        runtime.takeover(runtime.codex, 1).refusal()
        assert runtime.status()["seat"].startswith("ready:")
    else:
        runtime.ready(runtime.claude, 1).refusal()
        assert runtime.status()["seat"].startswith("releasing:")
    runtime.abort(runtime.claude, 1).success()


def test_newly_scanning_inactive_seat_cannot_publish_handover(runtime):
    runtime.register("claude:beta", "BETA")
    runtime.release().success()
    runtime.release_confirmed_inactive(runtime.claude, 1, earlier(30)).refusal(
        "confirmed", "registration", "inactive", "scan"
    )
    assert not (runtime.handover / "BETA.md").exists()


def test_confirmed_inactive_seat_can_lose_stale_registration_without_invalidating_release(runtime):
    beta = runtime.register("claude:beta", "BETA")
    runtime.change_registration_time(beta, earlier(120))
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1, earlier(30)).success()
    (runtime.home / "agent-sessions" / "claude-beta").unlink()
    runtime.invoke("handover", "check").success()
    runtime.ready(runtime.claude, 1).success()


def test_ready_replacement_can_abort_but_cannot_take_over(runtime):
    runtime.complete_release()
    new = runtime.register("claude:alpha")
    runtime.abort(runtime.claude, 1).refusal()
    runtime.mutate(
        new, "switch", "replace-coordinator", "--switch", 1, "--operator-confirmed"
    ).success()
    runtime.takeover(new, 1).refusal()
    runtime.abort(new, 1).success()


def plan_for(record, *, number=1, seat="ALPHA", kind="repo-file", destination="result.md"):
    return {
        "id": "result",
        "kind": kind,
        "destination": destination,
        "tag": f"MACP switch {number} · {seat}",
        "sha256": digest(record),
    }


def proof_for(plan):
    return {key: value for key, value in plan.items() if key != "kind"}


def receipt_payload(runtime, number, seat, entries):
    return {
        "switch": number,
        "seat": seat,
        "handover_sha256": digest((runtime.handover / f"{seat}.md").read_bytes()),
        "entries": entries,
    }


def test_local_filing_proof_is_checked_before_durable_receipt(runtime):
    tag = "MACP switch 1 · ALPHA\n"
    record = (tag + "The scratch result was verified.\n").encode()
    plan = plan_for(record)
    planned = runtime.json_file("plan.json", [plan])
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1, "--filing-plan", planned).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    runtime.ready(runtime.claude, 1).success()
    runtime.takeover(runtime.codex, 1).success()
    original = (runtime.handover / "ALPHA.md").read_bytes()
    receipt = receipt_payload(runtime, 1, "ALPHA", [proof_for(plan)])
    proof = runtime.json_file("proof.json", receipt)
    runtime.receive(runtime.codex, "ALPHA", 1).refusal("receipt", "proof", "plan")
    runtime.receive(runtime.claude, "ALPHA", 1, "--receipt-file", proof).refusal()
    runtime.receive(runtime.codex, "BETA", 1, "--receipt-file", proof).refusal()
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof).refusal()
    assert not runtime.receipt(1, "ALPHA").exists()
    result_file = runtime.repo / "result.md"
    result_file.write_bytes(record + record)
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof).refusal()
    result_file.write_text(tag + "Wrong record.\n")
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof).refusal()
    result_file.write_bytes(b"Unrelated text\r" + record)
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof).refusal()
    result_file.write_bytes(record)
    bad = runtime.json_file("bad.json", {**receipt, "handover_sha256": "0" * 64})
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", bad).refusal()
    assert (runtime.handover / "ALPHA.md").read_bytes() == original
    assert not runtime.receipt(1, "ALPHA").exists()
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof).success()
    assert runtime.receipt(1, "ALPHA").exists()
    assert not (runtime.handover / "ALPHA.md").exists()
    before_retry = runtime.status()["revision"]
    receipt_bytes = runtime.receipt(1, "ALPHA").read_bytes()
    runtime.receive(
        runtime.codex, "ALPHA", 1, "--receipt-file", proof, revision=before_retry - 1
    ).success()
    assert runtime.receipt(1, "ALPHA").read_bytes() == receipt_bytes
    assert runtime.status()["revision"] == before_retry


def test_external_proof_requires_attestation_without_network_access(runtime):
    plan = plan_for(
        "MACP switch 1 · ALPHA\nFiled remotely.\n".encode(),
        kind="external",
        destination="https://example.invalid/issues/17#comment-2",
    )
    runtime.release().success()
    runtime.write(
        runtime.claude, "ALPHA", 1, "--filing-plan", runtime.json_file("plan.json", [plan])
    ).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    runtime.ready(runtime.claude, 1).success()
    runtime.takeover(runtime.codex, 1).success()
    proof = runtime.json_file("proof.json", receipt_payload(runtime, 1, "ALPHA", [proof_for(plan)]))
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof).refusal()
    runtime.receive(
        runtime.codex, "ALPHA", 1, "--receipt-file", proof, "--external-verified"
    ).success()
    assert runtime.receipt(1, "ALPHA").exists()


def test_unsafe_plan_destination_is_refused(runtime):
    runtime.release().success()
    plan = plan_for(b"record\n", destination="../outside.md")
    proof = runtime.json_file("plan.json", [plan])
    runtime.write(runtime.claude, "ALPHA", 1, "--filing-plan", proof).refusal()
    assert not (runtime.handover / "ALPHA.md").exists()


def test_inherited_plan_cannot_be_erased_by_omitting_the_next_plan(runtime):
    record = "MACP switch 1 · BETA\nA release result survives the round trip.\n".encode()
    plan = plan_for(record, seat="BETA")
    planned = runtime.json_file("plan.json", [plan])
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
    runtime.complete_release(runtime.codex, "claude", number=2)
    runtime.takeover(runtime.claude, 2).success()
    beta = runtime.register("claude:beta", "BETA")
    runtime.receive(beta, "BETA", 2).refusal()
    (runtime.repo / "result.md").write_bytes(record)
    proof = runtime.json_file("proof.json", receipt_payload(runtime, 2, "BETA", [proof_for(plan)]))
    runtime.receive(beta, "BETA", 2, "--receipt-file", proof).success()
    assert runtime.receipt(2, "BETA").exists()
    assert not (runtime.handover / "BETA.md").exists()


def test_imported_legacy_handover_requires_a_review_attestation(runtime):
    runtime.legacy_handover()
    runtime.complete_release()
    runtime.takeover(runtime.codex, 1).success()
    beta = runtime.register("codex:beta", "BETA")
    runtime.receive(beta, "BETA", 1).refusal()
    proof = runtime.json_file(
        "legacy-proof.json",
        {**receipt_payload(runtime, 1, "BETA", []), "legacy_plan": []},
    )
    runtime.receive(beta, "BETA", 1, "--receipt-file", proof).refusal()
    runtime.receive(beta, "BETA", 1, "--receipt-file", proof, "--legacy-reviewed").success()
    assert runtime.receipt(1, "BETA").exists()


def test_takeover_preserves_a_modified_handover_and_rejects_path_escape(runtime):
    runtime.complete_release()
    alpha = runtime.handover / "ALPHA.md"
    bytes_before = alpha.read_bytes()
    outside = runtime.file("outside.md", bytes_before)
    alpha.unlink()
    alpha.symlink_to(outside)
    runtime.invoke("handover", "check", "ALPHA").refusal()
    runtime.takeover(runtime.codex, 1).refusal()
    assert alpha.is_symlink()
    assert outside.read_bytes() == bytes_before
    alpha.unlink()
    alpha.write_bytes(bytes_before)
    runtime.takeover(runtime.codex, 1).success()


def test_release_refuses_invalid_legacy_and_duplicate_rosters(runtime):
    frozen = runtime.roster.read_bytes()
    runtime.roster.write_bytes(frozen + frozen.splitlines(keepends=True)[0])
    runtime.release().refusal("roster", "duplicate")
    runtime.roster.write_bytes(frozen)
    runtime.seat.write_text("ready: claude -> codex · switch 1 · since 2030-01-01T09:00:00Z\n")
    runtime.release(revision=0).refusal()
    runtime.seat.write_text(INITIAL_SEAT)
    runtime.release().success()


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:switches/1/baseline/BETA.md",
        "after-write:switches/1/manifest.json",
        "after-write:switches/1/roster",
        "after-write:seat",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_release_crash_boundaries_recover_one_switch(runtime, point):
    baseline = runtime.legacy_handover()
    original = runtime.status()
    result = runtime.release(crash=point)
    assert result.code == CRASH_CODE, (point, result.out, result.err)
    interrupted = runtime.status()
    if point == "before-prepare":
        assert interrupted == original
        runtime.release().success()
    elif point == "after-clear":
        assert interrupted["pending"] is None
        runtime.release(revision=original["revision"]).success()
    else:
        assert interrupted["pending"]
        assert "read-only" in runtime.who().lower()
        runtime.recover(runtime.codex, interrupted["pending"]).refusal()
        runtime.recover(runtime.claude, interrupted["pending"]).success()
    final = runtime.status()
    assert final["seat"].startswith("releasing: claude -> codex")
    assert final["revision"] == original["revision"] + 1
    assert final["switch"] == 1
    assert final["pending"] is None
    assert (runtime.handover / "BETA.md").read_bytes() == baseline


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:handover/ALPHA.md",
        "after-write:switches/1/releases/ALPHA.json",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_handover_publication_recovers_matching_body_and_metadata(runtime, point):
    runtime.release().success()
    revision = runtime.status()["revision"]
    result = runtime.write(runtime.claude, "ALPHA", 1, crash=point)
    assert result.code == CRASH_CODE, (point, result.out, result.err)
    after_crash = runtime.status()
    if point in ("before-prepare", "after-clear"):
        assert after_crash["pending"] is None
        assert after_crash["revision"] == revision + int(point == "after-clear")
        runtime.write(runtime.claude, "ALPHA", 1, revision=revision).success()
        assert runtime.status()["revision"] == revision + 1
        return
    pending = runtime.status()["pending"]
    assert pending
    runtime.ready(runtime.claude, 1).refusal()
    runtime.recover(runtime.claude, pending).success()
    runtime.invoke("handover", "check", "ALPHA").success()
    assert (runtime.handover / "ALPHA.md").read_bytes().partition(b"\n")[2].endswith(BODY)
    assert runtime.status()["revision"] == revision + 1


@pytest.mark.parametrize("operation", ["ready", "takeover"])
@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:seat",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_ownership_phase_crashes_recover_under_the_right_registration(runtime, operation, point):
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    if operation == "takeover":
        runtime.ready(runtime.claude, 1).success()
        actor, other = runtime.codex, runtime.claude
        expected = "owner: codex"
    else:
        actor, other = runtime.claude, runtime.codex
        expected = "ready: claude -> codex"
    revision = runtime.status()["revision"]
    crashed = getattr(runtime, operation)(actor, 1, crash=point)
    assert crashed.code == CRASH_CODE, (point, crashed.out, crashed.err)
    after_crash = runtime.status()
    if point in ("before-prepare", "after-clear"):
        assert after_crash["pending"] is None
        assert after_crash["revision"] == revision + int(point == "after-clear")
        getattr(runtime, operation)(actor, 1, revision=revision).success()
        assert runtime.status()["revision"] == revision + 1
        return
    pending = runtime.status()["pending"]
    assert pending
    assert "read-only" in runtime.who(actor).lower()
    runtime.recover(other, pending).refusal()
    runtime.recover(actor, pending).success()
    final = runtime.status()
    assert final["pending"] is None
    assert final["revision"] == revision + 1
    assert final["seat"].startswith(expected)


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:switches/1/receipts/ALPHA.json",
        "after-write:handover/ALPHA.md",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_receive_never_consumes_a_handover_without_its_receipt(runtime, point):
    runtime.complete_release()
    runtime.takeover(runtime.codex, 1).success()
    old_revision = runtime.status()["revision"]
    result = runtime.receive(runtime.codex, "ALPHA", 1, crash=point)
    assert result.code == CRASH_CODE, (point, result.out, result.err)
    after_crash = runtime.status()
    if point in ("before-prepare", "after-clear"):
        assert after_crash["pending"] is None
        assert after_crash["revision"] == old_revision + int(point == "after-clear")
        runtime.receive(runtime.codex, "ALPHA", 1, revision=old_revision).success()
        assert runtime.status()["revision"] == old_revision + 1
        return
    pending = runtime.status()["pending"]
    assert pending
    handover = runtime.handover / "ALPHA.md"
    receipt = runtime.receipt(1, "ALPHA")
    if point == "after-write:switches/1/receipts/ALPHA.json":
        assert receipt.is_file() and handover.is_file()
    if not handover.is_file():
        assert receipt.is_file()
    runtime.recover(runtime.codex, pending).success()
    assert not handover.exists() and receipt.exists()
    assert runtime.status()["revision"] == old_revision + 1


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:archive/switch-1-abort-1",
        "after-write:handover/ALPHA.md",
        "after-write:handover/BETA.md",
        "after-write:seat",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_abort_crash_recovers_only_after_archive_and_restoration(runtime, point):
    baseline = runtime.legacy_handover()
    runtime.complete_release()
    current = runtime.handover / "BETA.md"
    previous = current.read_bytes()
    revision = runtime.status()["revision"]
    done = runtime.abort(runtime.claude, 1, crash=point)
    assert done.code == CRASH_CODE, (point, done.out, done.err)
    after_crash = runtime.status()
    if point in ("before-prepare", "after-clear"):
        assert after_crash["pending"] is None
        assert after_crash["revision"] == revision + int(point == "after-clear")
        runtime.abort(runtime.claude, 1, revision=revision).success()
        assert runtime.status()["revision"] == revision + 1
        return
    pending = runtime.status()["pending"]
    assert pending
    archive = runtime.home / "archive" / "switch-1-abort-1"
    if current.read_bytes() == baseline:
        assert (archive / "handover" / "BETA.md").read_bytes() == previous
    runtime.recover(runtime.claude, pending).success()
    assert current.read_bytes() == baseline
    assert (archive / "handover" / "BETA.md").read_bytes() == previous
    assert runtime.status()["seat"].startswith("owner: claude")
    assert runtime.status()["revision"] == revision + 1
    assert sorted((runtime.home / "archive").glob("switch-1-abort-*")) == [archive]


def test_pending_recovery_refuses_an_unexpected_third_file_value(runtime):
    original = runtime.seat.read_bytes()
    assert runtime.release(crash="after-prepare").code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    third = original.replace(b"owner: claude", b"owner: codex")
    runtime.seat.write_bytes(third)
    runtime.recover(runtime.claude, pending).refusal()
    assert runtime.seat.read_bytes() == third
    assert "read-only" in runtime.who().lower()
    runtime.seat.write_bytes(original)
    replacement = runtime.register("claude:alpha")
    runtime.recover(runtime.claude, pending).refusal()
    runtime.recover(replacement, pending).success()
    assert runtime.status()["seat"].startswith("releasing: claude -> codex")


def test_displaced_and_inactive_registrations_cannot_start_release(runtime):
    successor = runtime.register("claude:alpha")
    runtime.release(runtime.claude).refusal("registration", "displaced")
    runtime.change_registration_time(successor, earlier(2 * 3600))
    runtime.release(successor).refusal("inactive", "registration")
    assert runtime.status()["revision"] == 0
    active = runtime.register("claude:alpha")
    runtime.release(active).success()


def test_plan_structure_and_required_proofs_fail_without_consuming_handover(runtime):
    runtime.release().success()
    tag = "MACP switch 1 · ALPHA\n"
    record = (tag + "Filed result.\n").encode()
    plan = plan_for(record)
    for broken in (
        [plan, plan],
        [{**plan, "tag": "MACP switch 1 · BETA"}],
        [{**plan, "sha256": "unknown-hash"}],
        [{**plan, "kind": "unknown-service"}],
        [{**plan, "kind": "external", "destination": "file:///unsafe"}],
    ):
        invalid = runtime.json_file("invalid-plan.json", broken)
        runtime.write(runtime.claude, "ALPHA", 1, "--filing-plan", invalid).refusal()
    assert not (runtime.handover / "ALPHA.md").exists()
    plan_file = runtime.json_file("valid-plan.json", [plan])
    runtime.write(runtime.claude, "ALPHA", 1, "--filing-plan", plan_file).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    runtime.ready(runtime.claude, 1).success()
    runtime.takeover(runtime.codex, 1).success()
    original_handover = (runtime.handover / "ALPHA.md").read_bytes()
    result_file = runtime.repo / "result.md"
    escaped = runtime.file("result-outside-repo.md", record)
    result_file.symlink_to(escaped)
    good_entry = proof_for(plan)
    receipt = receipt_payload(runtime, 1, "ALPHA", [good_entry])
    good_proof = runtime.json_file("proof.json", receipt)
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", good_proof).refusal()
    result_file.unlink()
    result_file.write_bytes(record)
    for entries in ([], [good_entry, good_entry], [{**good_entry, "id": "wrong"}]):
        bad = runtime.json_file("bad-proof.json", {**receipt, "entries": entries})
        runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", bad).refusal()
    assert not runtime.receipt(1, "ALPHA").exists()
    assert (runtime.handover / "ALPHA.md").read_bytes() == original_handover
    runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", good_proof).success()


def test_recovery_refuses_wrong_transaction_id_and_requires_confirmed_operator(runtime):
    result = runtime.release(crash="after-prepare")
    assert result.code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    runtime.recover(runtime.claude, "wrong-transaction").refusal()
    runtime.invoke("switch", "recover", "--transaction", pending, actor=runtime.claude).refusal(
        "confirm"
    )
    assert runtime.status()["pending"] == pending
    runtime.recover(runtime.claude, pending).success()
    committed = runtime.status()
    retry = json.loads(runtime.recover(runtime.claude, pending).success())
    assert retry["recovery"] == "committed"
    assert runtime.status() == committed


def test_switch_metadata_and_archive_never_store_plaintext_registration_tokens(runtime):
    runtime.complete_release()
    runtime.abort(runtime.claude, 1).success()
    for folder in ("switches", "archive", "handover"):
        for path in (runtime.home / folder).rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                for actor in (runtime.claude, runtime.codex):
                    if actor.token.encode() in data:
                        pytest.fail(
                            f"Plaintext registration token in {path.relative_to(runtime.home)}",
                            pytrace=False,
                        )


@pytest.mark.parametrize("operation", ["ready", "takeover"])
def test_inactive_seat_rescan_cancels_precommit_transition_and_allows_abort(runtime, operation):
    beta = runtime.register("claude:beta", "BETA")
    runtime.change_registration_time(beta, earlier(120))
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1, earlier(30)).success()
    if operation == "takeover":
        runtime.ready(runtime.claude, 1).success()
        actor = runtime.codex
    else:
        actor = runtime.claude
    revision = runtime.status()["revision"]
    result = getattr(runtime, operation)(actor, 1, crash="after-write:seat")
    assert result.code == CRASH_CODE, (result.out, result.err)
    pending = runtime.status()["pending"]
    assert pending
    runtime.invoke("watch", "--minutes", "0", actor=beta).success()
    recovered = json.loads(runtime.recover(actor, pending).success())
    assert recovered["recovery"] == "cancelled"
    status = runtime.status()
    assert status["revision"] == revision
    assert status["pending"] is None
    expected = "ready: claude -> codex" if operation == "takeover" else "releasing: claude -> codex"
    assert status["seat"].startswith(expected)
    veto = runtime.home / "switches" / "1" / "vetoes" / f"{pending}.json"
    assert "inactive confirmation" in json.loads(veto.read_text())["reason"]
    assert json.loads(runtime.recover(actor, pending).success())["recovery"] == "cancelled"
    runtime.abort(runtime.claude, 1).success()
    after_abort = runtime.status()
    assert after_abort["seat"].startswith("owner: claude")
    assert json.loads(runtime.recover(actor, pending).success())["recovery"] == "cancelled"
    assert runtime.status() == after_abort


def test_recovery_clears_already_committed_takeover_despite_later_scan(runtime):
    beta = runtime.register("claude:beta", "BETA")
    runtime.change_registration_time(beta, earlier(120))
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1, earlier(30)).success()
    runtime.ready(runtime.claude, 1).success()
    result = runtime.takeover(runtime.codex, 1, crash="after-write:switches/control.json")
    assert result.code == CRASH_CODE, (result.out, result.err)
    pending = runtime.status()["pending"]
    assert pending
    runtime.invoke("watch", "--minutes", "0", actor=beta).success()
    runtime.recover(runtime.codex, pending).success()
    assert runtime.status()["seat"].startswith("owner: codex")
    assert runtime.status()["pending"] is None


def test_owner_stays_read_only_after_missing_or_conflicting_handover(runtime):
    runtime.complete_release()
    runtime.takeover(runtime.codex, 1).success()
    handover = runtime.handover / "ALPHA.md"
    original = handover.read_bytes()
    handover.unlink()
    assert "missing its guarded handover and durable receipt" in runtime.who(runtime.codex)
    runtime.release(runtime.codex, target="claude").refusal("missing")
    handover.symlink_to(runtime.home / "unavailable")
    assert "read-only" in runtime.who(runtime.codex).lower()
    handover.unlink()
    handover.write_bytes(original)
    runtime.receive(runtime.codex, "ALPHA", 1).success()
    assert "drives" in runtime.who(runtime.codex)
    handover.write_bytes(original)
    assert "both an outstanding handover and a receipt" in runtime.who(runtime.codex)


def test_recovery_actor_record_identifies_replacement_without_raw_token(runtime):
    assert runtime.release(crash="after-prepare").code == CRASH_CODE
    pending = runtime.status()["pending"]
    replacement = runtime.register("claude:successor")
    runtime.recover(replacement, pending).success()
    records = list((runtime.home / "switches" / "1" / "recoveries").glob(f"{pending}-*.json"))
    assert len(records) == 1
    data = records[0].read_text()
    entry = json.loads(data)
    assert entry["actor"]["address"] == replacement.address
    assert entry["actor"]["seat"] == "ALPHA"
    assert replacement.token not in data
    assert runtime.claude.token not in data


def test_veto_remains_durable_when_recovery_stops_before_rollback(runtime):
    beta = runtime.register("claude:beta", "BETA")
    runtime.change_registration_time(beta, earlier(120))
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1, earlier(30)).success()
    runtime.ready(runtime.claude, 1).success()
    assert runtime.takeover(runtime.codex, 1, crash="after-write:seat").code == CRASH_CODE
    pending = runtime.status()["pending"]
    runtime.invoke("watch", "--minutes", "0", actor=beta).success()
    result = runtime.invoke(
        "switch",
        "recover",
        "--transaction",
        pending,
        "--operator-confirmed",
        actor=runtime.codex,
        crash=f"after-write:switches/1/vetoes/{pending}.json",
    )
    assert result.code == CRASH_CODE
    assert runtime.status()["pending"] == pending
    (runtime.home / "agent-sessions" / "claude-beta").unlink()
    recovery = json.loads(runtime.recover(runtime.codex, pending).success())
    assert recovery["recovery"] == "cancelled"
    assert recovery["seat"].startswith("ready: claude -> codex")
    runtime.abort(runtime.claude, 1).success()


def test_conflicting_receipt_preserves_handover_and_revision(runtime):
    runtime.complete_release()
    runtime.takeover(runtime.codex, 1).success()
    handover = runtime.handover / "ALPHA.md"
    stored = handover.read_bytes()
    receipt = runtime.receipt(1, "ALPHA")
    receipt.parent.mkdir()
    receipt.write_bytes(b'{"conflict": true}\n')
    before = runtime.status()
    runtime.receive(runtime.codex, "ALPHA", 1).refusal("conflicting receipt")
    assert handover.read_bytes() == stored
    assert receipt.read_bytes() == b'{"conflict": true}\n'
    assert runtime.status() == before


def test_abort_is_a_single_revision_and_cannot_revoke_committed_ownership(runtime):
    runtime.complete_release()
    revision = runtime.status()["revision"]
    runtime.abort(runtime.claude, 1, revision=revision).success()
    aborted = runtime.status()
    runtime.abort(runtime.claude, 1, revision=revision).success()
    runtime.abort(runtime.claude, 1).refusal("switch number", "active")
    assert runtime.status() == aborted
    assert aborted["revision"] == revision + 1
    runtime.complete_release(number=2)
    runtime.takeover(runtime.codex, 2).success()
    taken_over = runtime.status()
    runtime.abort(runtime.claude, 2).refusal("no guarded switch in progress")
    assert runtime.status() == taken_over
    assert taken_over["seat"].startswith("owner: codex")


def test_confirmation_and_authority_are_checked_before_guarded_changes(runtime):
    runtime.release().success()
    before = runtime.status()
    runtime.write(runtime.claude, "BETA", 1, "--inactive-confirmed-at", earlier()).refusal(
        "confirm"
    )
    rogue = runtime.register("claude:observer", "BETA")
    runtime.change_registration_time(rogue, earlier(120))
    runtime.release_confirmed_inactive(rogue, 1).refusal("coordinator")
    runtime.mutate(
        runtime.claude, "switch", "abort", "--switch", 1, "--reason-file", runtime.reason
    ).refusal("confirm")
    runtime.mutate(runtime.claude, "switch", "replace-coordinator", "--switch", 1).refusal(
        "confirm"
    )
    flags = ("switch", "replace-coordinator", "--switch", 1, "--operator-confirmed")
    runtime.mutate(runtime.codex, *flags).refusal("outgoing")
    runtime.mutate(runtime.claude, *flags).refusal("already")
    assert runtime.status() == before
    runtime.write(runtime.claude, "ALPHA", 1).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    runtime.ready(runtime.claude, 1).success()
    ready = runtime.status()
    runtime.mutate(
        runtime.codex, "seat", "take-over", "--switch", 1, "--coordinator", "ALPHA"
    ).refusal("confirm")
    assert runtime.status() == ready


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:switches/1/manifest.json",
        "after-write:switches/control.json",
        "before-clear",
        "after-clear",
    ],
)
def test_coordinator_replacement_recovers_exactly_once(runtime, point):
    runtime.complete_release()
    successor = runtime.register("claude:successor")
    flags = ("switch", "replace-coordinator", "--switch", 1, "--operator-confirmed")
    previous = runtime.status()
    result = runtime.mutate(successor, *flags, crash=point)
    assert result.code == CRASH_CODE, (point, result.out, result.err)
    interrupted = runtime.status()
    if point in ("before-prepare", "after-clear"):
        assert interrupted["pending"] is None
        assert interrupted["revision"] == previous["revision"] + int(point == "after-clear")
        runtime.mutate(successor, *flags, revision=previous["revision"]).success()
    else:
        assert interrupted["pending"]
        runtime.recover(runtime.codex, interrupted["pending"]).refusal("matching agent")
        runtime.recover(successor, interrupted["pending"]).success()
    current = runtime.status()
    assert current["revision"] == previous["revision"] + 1
    assert current["pending"] is None
    manifest = json.loads((runtime.home / "switches" / "1" / "manifest.json").read_bytes())
    assert manifest["coordinator"]["address"] == successor.address
    runtime.abort(runtime.claude, 1).refusal("coordinator")
    runtime.abort(successor, 1).success()


@pytest.mark.parametrize("new_body", [b"New work.\n\n", b"New work.\r\n\r\n"])
def test_bootstrap_imports_minute_precision_inactive_handover(runtime, new_body):
    previous = (
        "switch: 0 · seat: BETA · codex -> claude · status: no live session, "
        "confirmed by the operator at 2020-01-01T08:00Z\n"
    ).encode() + CARRIED
    inherited = runtime.handover / "BETA.md"
    inherited.write_bytes(previous)
    runtime.release().success()
    body_file = runtime.file("trailing-blank-line.md", new_body)
    runtime.release_confirmed_inactive(runtime.claude, 1, body=body_file).success()
    body = inherited.read_bytes().partition(b"\n")[2]
    assert body == new_body + b"## Unread from switch 0 (codex -> claude)\n" + CARRIED


@pytest.mark.parametrize("name", ["seat", "switches/control.json"])
def test_malformed_committed_data_has_json_status_and_read_only_diagnostic(runtime, name):
    runtime.release().success()
    path = runtime.home / name
    path.write_bytes(b"malformed data\n")
    status = runtime.status()
    assert status["diagnostic"]
    assert status["revision"] is None
    assert "read-only" in runtime.who().lower()
    assert path.read_bytes() == b"malformed data\n"


def test_abort_archives_and_preserves_unowned_handovers(runtime):
    runtime.release().success()
    evidence = {
        "handover/ALPHA.md": b"Unowned roster handover\n",
        "handover/GAMMA.md": b"Non-roster handover\n",
    }
    for relative, payload in evidence.items():
        (runtime.home / relative).write_bytes(payload)
    runtime.abort(runtime.claude, 1).success()
    archive = runtime.home / "archive" / "switch-1-abort-1"
    manifest = json.loads((archive / "manifest.json").read_bytes())
    assert manifest["preserved_handovers"] == sorted(evidence)
    for relative, payload in evidence.items():
        assert (runtime.home / relative).read_bytes() == payload
        assert (archive / relative).read_bytes() == payload
        assert manifest["sha256"][relative] == digest(payload)


def test_abort_refuses_to_overwrite_an_unowned_handover(runtime):
    runtime.legacy_handover()
    runtime.release().success()
    unowned = runtime.handover / "BETA.md"
    unowned.write_bytes(b"Replacement without release metadata\n")
    before = runtime.status()
    runtime.abort(runtime.claude, 1).refusal("unowned")
    assert runtime.status() == before
    assert unowned.read_bytes() == b"Replacement without release metadata\n"


def test_bad_abort_archive_refuses_recovery_without_writing_audit(runtime):
    runtime.complete_release()
    result = runtime.abort(runtime.claude, 1, crash="after-write:archive/switch-1-abort-1")
    assert result.code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    reason = runtime.home / "archive" / "switch-1-abort-1" / "reason.txt"
    original = reason.read_bytes()
    reason.write_bytes(b"Different archive evidence\n")
    recoveries = runtime.home / "switches" / "1" / "recoveries"
    runtime.recover(runtime.claude, pending).refusal("archive")
    assert not recoveries.exists()
    assert runtime.status()["pending"] == pending
    reason.write_bytes(original)
    runtime.recover(runtime.claude, pending).success()
    assert len(list(recoveries.glob(f"{pending}-*.json"))) == 1


def test_recover_receipt_refuses_a_third_handover_value(runtime):
    runtime.complete_release()
    runtime.takeover(runtime.codex, 1).success()
    assert runtime.receive(runtime.codex, "ALPHA", 1, crash="after-prepare").code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    handover = runtime.handover / "ALPHA.md"
    expected = handover.read_bytes()
    handover.write_bytes(b"Unexpected third value\n")
    runtime.recover(runtime.codex, pending).refusal("third", "unexpected")
    assert handover.read_bytes() == b"Unexpected third value\n"
    assert not runtime.receipt(1, "ALPHA").exists()
    assert runtime.status()["pending"] == pending
    handover.write_bytes(expected)
    runtime.recover(runtime.codex, pending).success()
    assert runtime.receipt(1, "ALPHA").exists()


@pytest.mark.parametrize("durable", [False, True])
def test_recovery_rechecks_local_filing_until_receipt_is_durable(runtime, durable):
    record = "MACP switch 1 · ALPHA\nVerified work.\n".encode()
    plan = plan_for(record)
    proposed = runtime.json_file("plan.json", [plan])
    runtime.release().success()
    runtime.write(runtime.claude, "ALPHA", 1, "--filing-plan", proposed).success()
    runtime.release_confirmed_inactive(runtime.claude, 1).success()
    runtime.ready(runtime.claude, 1).success()
    runtime.takeover(runtime.codex, 1).success()
    evidence = runtime.repo / "result.md"
    evidence.write_bytes(record)
    proof = runtime.json_file("proof.json", receipt_payload(runtime, 1, "ALPHA", [proof_for(plan)]))
    receipt = runtime.receipt(1, "ALPHA")
    handover = runtime.handover / "ALPHA.md"
    point = "after-write:switches/1/receipts/ALPHA.json" if durable else "after-prepare"
    result = runtime.receive(runtime.codex, "ALPHA", 1, "--receipt-file", proof, crash=point)
    assert result.code == CRASH_CODE
    pending = runtime.status()["pending"]
    assert pending
    original = handover.read_bytes()
    assert receipt.exists() is durable
    evidence.unlink()
    if not durable:
        runtime.recover(runtime.codex, pending).refusal("filing proof", "result.md")
        assert runtime.status()["pending"] == pending
        assert handover.read_bytes() == original
        assert not receipt.exists()
        evidence.write_bytes(record)
    runtime.recover(runtime.codex, pending).success()
    assert runtime.status()["pending"] is None
    assert receipt.exists() and not handover.exists()
