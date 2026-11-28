"""Scratch-runtime checks for 2.1 cutover and thread-scoped recovery."""

import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

CRASH = 73


def utc(ago=0):
    return (datetime.now(timezone.utc) - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Runtime:
    def __init__(self, base):
        self.base = base
        self.home = base / "runtime"
        self.home.mkdir()
        self.body = base / "notes.md"
        self.body.write_text("Isolated scratch conversation.\n")
        self.env = dict(
            os.environ,
            MACP_HOME=str(self.home),
        )

    def write(self, relative, data):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def call(self, *args, actor=None, crash=None):
        argv = list(map(str, args))
        if actor:
            argv.extend(("--as", actor[0], "--token", actor[1]))
        driver = ["-m", "macp.cli"]
        if crash:
            module, point = crash
            script = (
                "import os, sys\nfrom macp import cli, " + module + " as target\n"
                "def checkpoint(label):\n"
                f"    if label == {point!r}: os._exit({CRASH})\n"
                "target._checkpoint = checkpoint\nsys.exit(cli.main())\n"
            )
            driver = ["-c", script]
        try:
            result = subprocess.run(
                [sys.executable, *driver, *argv],
                cwd=self.base,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail("Scratch MACP operation timed out", pytrace=False)
        if result.returncode == CRASH:
            lock = self.home / "agent-sessions" / ".lock"
            if lock.exists():
                past = time.time() - 60
                os.utime(lock, (past, past))
        return SimpleNamespace(
            returncode=result.returncode, stdout=result.stdout, stderr=result.stderr
        )

    def data(self, *args, **kwargs):
        result = self.call(*args, **kwargs)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def legacy(self, agent="claude", title="operator"):
        token = secrets.token_hex(16)
        self.write(
            f"agent-sessions/{agent}-{title}",
            (
                f"agent: {agent}\nname: {title}\nmacp: 2.0\nstarted: {utc(60)}\n"
                f"last-scan: {utc()}\nliveness: 1\ntoken: {token}\ntest-only: false\n"
            ).encode(),
        )
        return f"{agent}:{title}", token

    def register(self, agent, title):
        result = self.data("register", "--as", agent, "--title", title, "--json")
        return result["address"], result["token"]

    def migrate(self, actor, **kwargs):
        return self.call(
            "routing",
            "migrate",
            "--expect-revision",
            0,
            "--operator-confirmed",
            actor=actor,
            **kwargs,
        )

    def open(self, actor, target):
        result = self.call(
            "open",
            "--to",
            target,
            "--topic",
            "isolated",
            "--body-file",
            self.body,
            "--global",
            actor=actor,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def retire(self, actor):
        result = self.call("unregister", actor=actor)
        assert result.returncode == 0, result.stderr

    def orphan_status(self, name, actor):
        return self.data("thread", "orphan-status", name, "--json", actor=actor)

    def successor(self, name, actor, target, history, *extra, **kwargs):
        return self.call(
            "thread",
            "successor",
            name,
            "--to",
            target,
            "--expect-history",
            history,
            "--operator-confirmed",
            "--body-file",
            self.body,
            *extra,
            actor=actor,
            **kwargs,
        )


@pytest.fixture
def runtime(tmp_path):
    return Runtime(tmp_path)


def test_drained_cutover_preserves_history_and_uses_fresh_slots(runtime):
    actor = runtime.legacy()
    basename = f"20260102T000000Z__{actor[0]}__codex:{'1' * 32}__historical"
    history = runtime.write(f"messages/{basename}/opening.md", b"Historic mail.\n")
    cursor = runtime.write("state/claude-operator.json", b"Historic cursor.\n")
    receipt = runtime.write("transactions/active/receipts/old.json", b"Historic receipt.\n")
    marker = runtime.home / "routing" / "control.json"
    assert runtime.data("routing", "status", "--json")["open_threads"] == [basename]
    refused = runtime.migrate(actor)
    assert refused.returncode != 0 and basename in refused.stderr
    assert not marker.exists()

    closed = history.parent.with_name(basename + ".closed")
    history.parent.rename(closed)
    before_registry = (runtime.home / "agent-sessions" / "claude-operator").read_bytes()
    assert runtime.migrate(actor).returncode == 0
    assert runtime.migrate(actor).returncode == 0
    assert (closed / "opening.md").read_bytes() == b"Historic mail.\n"
    assert cursor.read_bytes() == b"Historic cursor.\n"
    assert receipt.read_bytes() == b"Historic receipt.\n"
    assert (runtime.home / "agent-sessions" / "claude-operator").read_bytes() == before_registry
    assert not (runtime.home / "agent-sessions" / "2.1").exists()
    current = runtime.register("claude", "Operator")
    assert len(current[0].split(":")[1]) == 32
    if current[1] == actor[1]:
        pytest.fail("Cutover reused a historical registration token", pytrace=False)
    assert runtime.call("watch", "--minutes", 0, actor=actor).returncode != 0


@pytest.mark.parametrize("boundary", ["before-marker", "after-marker"])
def test_cutover_has_one_durable_visibility_point(runtime, boundary):
    actor = runtime.legacy()
    assert runtime.migrate(actor, crash=("routing", boundary)).returncode == CRASH
    marker = runtime.home / "routing" / "control.json"
    assert marker.exists() is (boundary == "after-marker")
    assert runtime.data("routing", "status", "--json")["mode"] == (
        "current" if marker.exists() else "legacy"
    )
    assert runtime.migrate(actor).returncode == 0
    assert json.loads(marker.read_bytes())["revision"] == 1


def test_committed_cutover_replay_accepts_exact_historical_request(runtime):
    actor = runtime.legacy()
    assert runtime.migrate(actor).returncode == 0
    marker = runtime.home / "routing" / "control.json"
    receipt = marker.read_bytes()
    old_slot = runtime.home / "agent-sessions" / "claude-operator"
    old_slot.unlink()
    assert runtime.migrate(actor).returncode == 0
    assert runtime.migrate((actor[0], secrets.token_hex(16))).returncode != 0
    assert marker.read_bytes() == receipt


def test_cutover_refuses_to_activate_uncommitted_native_slots(runtime):
    actor = runtime.legacy()
    slot = runtime.write(f"agent-sessions/2.1/codex-{'a' * 32}.json", b"Uncommitted slot\n")
    status = runtime.data("routing", "status", "--json")
    assert any("uncommitted" in item for item in status["diagnostics"])
    assert runtime.migrate(actor).returncode != 0
    assert slot.read_bytes() == b"Uncommitted slot\n"
    assert not (runtime.home / "routing" / "control.json").exists()


@pytest.mark.parametrize(
    ("path", "data", "diagnostic"),
    [
        ("messages/misplaced.txt", b"Leave this file intact.\n", "invalid legacy mailbox entry"),
        ("transactions/active", b"Malformed scope.\n", "unsafe authority transaction scope"),
        ("projects/invalid/notes", b"Unknown project.\n", "invalid legacy project storage"),
        ("seat", b"Unadopted authority.\n", "finish the 1.x authority adoption"),
        ("routing/ids", b"Unexpected routing file.\n", "expected a directory: routing/ids"),
    ],
)
def test_cutover_preserves_invalid_inventory_and_reports_the_blocker(
    runtime, path, data, diagnostic
):
    actor = runtime.legacy()
    stored = runtime.write(path, data)
    assert any(
        diagnostic in item for item in runtime.data("routing", "status", "--json")["diagnostics"]
    )
    refused = runtime.migrate(actor)
    assert refused.returncode != 0 and diagnostic in refused.stderr
    assert stored.read_bytes() == data
    assert not (runtime.home / "routing" / "control.json").exists()


@pytest.mark.parametrize(
    ("changes", "diagnostic"),
    [
        ({"revision": 2}, "invalid routing format marker"),
        ({"source": "2.0"}, "contradictory source or actor"),
    ],
)
def test_invalid_committed_marker_refuses_registration(runtime, changes, diagnostic):
    original = runtime.register("claude", "Operator")
    marker = runtime.home / "routing" / "control.json"
    damaged = json.dumps({**json.loads(marker.read_bytes()), **changes}).encode()
    marker.write_bytes(damaged)
    for result in (
        runtime.call("routing", "status", "--json"),
        runtime.call("register", "--as", "codex", "--title", "Another"),
        runtime.call("watch", "--minutes", 0, actor=original),
    ):
        assert result.returncode != 0 and diagnostic in (result.stderr or result.stdout)
    assert marker.read_bytes() == damaged
    assert not list((runtime.home / "agent-sessions" / "2.1").glob("codex-*.json"))


def test_cutover_requires_confirmation_and_no_pending_legacy_switch(runtime):
    actor = runtime.legacy()
    register = runtime.call("register", "--as", "codex", "--title", "Another")
    assert register.returncode != 0 and "routing is not initialized" in register.stderr
    refused = runtime.call("routing", "migrate", "--expect-revision", 0, actor=actor)
    assert refused.returncode != 0 and "--operator-confirmed" in refused.stderr
    pending = runtime.write("switches/pending/receipt", b"Legacy switch still in progress.\n")
    assert runtime.data("routing", "status", "--json")["pending_authority"] == ["legacy-switch"]
    assert runtime.migrate(actor).returncode != 0
    assert pending.read_bytes() == b"Legacy switch still in progress.\n"
    assert not (runtime.home / "routing" / "control.json").exists()


def test_unknown_registry_slot_prevents_cutover(runtime):
    actor = runtime.legacy()
    unknown = runtime.write("agent-sessions/unrecognized-record", b"Unknown registry format.\n")
    status = runtime.data("routing", "status", "--json")
    assert status["diagnostics"] == ["could not verify the historical registration inventory"]
    assert runtime.migrate(actor).returncode != 0
    assert unknown.read_bytes() == b"Unknown registry format.\n"
    assert not (runtime.home / "routing" / "control.json").exists()


@pytest.mark.parametrize("scope", ["active", "migration", f"repo-{'a' * 64}"])
def test_in_flight_scoped_authority_blocks_routing_cutover(runtime, scope):
    actor = runtime.legacy()
    pending = runtime.write(
        f"transactions/{scope}/pending/manifest.json", b"Preserved pending bytes\n"
    )
    status = runtime.data("routing", "status", "--json")
    assert status["pending_authority"] == [scope]
    refused = runtime.migrate(actor)
    assert refused.returncode != 0 and scope in refused.stderr
    assert pending.read_bytes() == b"Preserved pending bytes\n"
    assert not (runtime.home / "routing" / "control.json").exists()


def test_live_legacy_claim_and_eligible_release_block_cutover(runtime):
    actor = runtime.legacy()
    common = runtime.base / "repo" / ".git"
    common.mkdir(parents=True)
    info = common.stat()
    key = hashlib.sha256(os.fsencode(common.resolve())).hexdigest()
    identity = {
        "key": key,
        "common_dir": str(common.resolve()),
        "device": info.st_dev,
        "inode": info.st_ino,
        "birth_ns": None,
    }
    author = {
        "address": actor[0],
        "generation": hashlib.sha256(actor[1].encode()).hexdigest(),
        "liveness": 1,
    }
    ownership = {
        "identity": identity,
        "owner": "claude",
        "revision": 1,
        "release": None,
        "commit": {
            "id": "1" * 32,
            "intent": "2" * 64,
            "actor": author,
            "operation": "claim",
            "expected": 0,
        },
        "decision": {"action": "claim", "at": utc()},
    }
    runtime.write(f"projects/{key}/identity.json", json.dumps(identity).encode())
    preserved = runtime.write(f"projects/{key}/ownership.json", json.dumps(ownership).encode())
    claim = runtime.write(
        f"projects/{key}/claims/{author['generation']}.json",
        json.dumps({"actor": author, "revision": 1}).encode(),
    )
    assert runtime.data("routing", "status", "--json")["live_claims"] == [
        {"project": key, "address": actor[0]}
    ]
    assert runtime.migrate(actor).returncode != 0
    claim.unlink()
    incoming = runtime.legacy("codex", "recipient")
    receiver = {
        "address": incoming[0],
        "generation": hashlib.sha256(incoming[1].encode()).hexdigest(),
        "liveness": 1,
    }
    ownership["release"] = {
        "outgoing": author,
        "incoming": receiver,
        "at": utc(),
        "reference": None,
    }
    ownership["commit"]["operation"] = ownership["decision"]["action"] = "release"
    preserved.write_bytes(json.dumps(ownership).encode())
    assert runtime.data("routing", "status", "--json")["eligible_releases"] == [
        {"project": key, "to": incoming[0]}
    ]
    assert runtime.migrate(actor).returncode != 0
    slot = runtime.home / "agent-sessions" / "codex-recipient"
    slot.write_bytes(slot.read_bytes() + f"host-ended: {utc()}\n".encode())
    before = preserved.read_bytes()
    assert runtime.migrate(actor).returncode == 0
    assert preserved.read_bytes() == before


def test_retired_route_keeps_claim_bytes_without_live_authority(runtime):
    actor = runtime.register("claude", "Owner")
    repository = runtime.base / "repository"
    subprocess.run(["git", "init", "-q", str(repository)], check=True, capture_output=True)
    result = runtime.data(
        "repo", "claim", "--project", repository, "--expect-revision", 0, actor=actor
    )
    assert [claim["address"] for claim in result["claims"]] == [actor[0]]
    claim = next((runtime.home / "projects" / result["project"] / "claims").glob("*.json"))
    evidence = claim.read_bytes()
    runtime.retire(actor)
    status = runtime.data("repo", "status", "--project", repository, "--json")
    assert status["owner"] == "claude" and status["claims"] == []
    assert claim.read_bytes() == evidence


def test_idle_mail_requires_explicit_scoped_abandonment(runtime):
    first, second = runtime.register("claude", "Sender"), runtime.register("codex", "Recipient")
    replacement = runtime.register("codex", "Successor")
    thread = runtime.open(first, second[0])
    path = runtime.home / "agent-sessions" / "2.1" / (second[0].replace(":", "-", 1) + ".json")
    registration = json.loads(path.read_bytes())
    registration.update({"started": utc(7200), "last-scan": utc(7200)})
    path.write_text(json.dumps(registration) + "\n")
    status = runtime.orphan_status(thread, first)
    assert status["participants"]["recipient"]["state"] == "idle"
    assert runtime.successor(thread, first, replacement[0], status["history"]).returncode != 0
    opened = runtime.successor(
        thread, first, replacement[0], status["history"], "--abandoned-id", second[0]
    )
    assert opened.returncode == 0, opened.stderr
    fresh = json.loads(opened.stdout)["disposition"]["successor"]
    assert second[0] not in fresh
    assert runtime.orphan_status(thread, first)["history"] == status["history"]
    assert runtime.orphan_status(fresh, replacement)["participants"]["recipient"]["state"] == "live"


@pytest.mark.parametrize(
    "boundary",
    ["after-prepare", "after-link", "after-disposition", "after-successor", "after-clear"],
)
def test_successor_recovers_exactly_once(runtime, boundary):
    first, second = runtime.register("claude", "Sender"), runtime.register("codex", "Recipient")
    replacement = runtime.register("codex", "Successor")
    thread = runtime.open(first, second[0])
    runtime.retire(second)
    history = runtime.orphan_status(thread, first)["history"]
    crashed = runtime.successor(thread, first, replacement[0], history, crash=("orphans", boundary))
    assert crashed.returncode == CRASH, crashed.stderr
    interrupted = runtime.orphan_status(thread, first)
    state = interrupted["pending"] or interrupted["disposition"]
    assert state is not None
    if boundary == "after-successor":
        unpublished = runtime.call("watch", "--minutes", 0, actor=replacement)
        assert unpublished.returncode == 0, unpublished.stderr
        assert all(
            json.loads(line)["event"] != "request" for line in unpublished.stdout.splitlines()
        )
    recovery = ("thread", "recover", thread, "--transaction", state["id"], "--operator-confirmed")
    wrong = runtime.register("claude", "Another sender")
    assert runtime.call(*recovery, actor=wrong).returncode != 0
    fixed = runtime.data(*recovery, actor=first)
    assert runtime.data(*recovery, actor=first) == fixed
    assert fixed["pending"] is None and fixed["history"] == history
    assert len(list((runtime.home / "messages").glob("*__successor-*"))) == 1
    if boundary == "after-successor":
        published = runtime.call("watch", "--minutes", 0, actor=replacement)
        assert published.returncode == 0, published.stderr
        assert any(json.loads(line)["event"] == "request" for line in published.stdout.splitlines())


def test_unexpected_thread_bytes_block_recovery_before_publication(runtime):
    first, second = runtime.register("claude", "Sender"), runtime.register("codex", "Recipient")
    replacement = runtime.register("codex", "Successor")
    thread = runtime.open(first, second[0])
    runtime.retire(second)
    history = runtime.orphan_status(thread, first)["history"]
    assert (
        runtime.successor(
            thread, first, replacement[0], history, crash=("orphans", "after-prepare")
        ).returncode
        == CRASH
    )
    state = runtime.orphan_status(thread, first)["pending"]
    original = next((runtime.home / "messages" / thread).glob("*.md"))
    before = original.read_bytes()
    original.write_bytes(before + b"Unexpected outside edit.\n")
    recovery = ("thread", "recover", thread, "--transaction", state["id"], "--operator-confirmed")
    failed = runtime.call(*recovery, actor=first)
    assert failed.returncode != 0 and "third state" in failed.stderr
    assert not list((runtime.home / "messages").glob("*__successor-*"))
    original.write_bytes(before)
    assert runtime.data(*recovery, actor=first)["disposition"]["successor"]


def test_orphan_archive_keeps_original_mail_and_needs_exact_history(runtime):
    first, second = runtime.register("claude", "Sender"), runtime.register("codex", "Recipient")
    thread = runtime.open(first, second[0])
    runtime.retire(second)
    mail = next((runtime.home / "messages" / thread).glob("*.md"))
    before = mail.read_bytes()
    status = runtime.orphan_status(thread, first)
    command = (
        "thread",
        "orphan-close",
        thread,
        "--operator-confirmed",
        "--reason-file",
        runtime.body,
    )
    assert runtime.call(*command, "--expect-history", "a" * 64, actor=first).returncode != 0
    result = runtime.data(*command, "--expect-history", status["history"], actor=first)
    assert result["disposition"]["operation"] == "orphan-close"
    assert result["disposition"]["successor"] is None
    assert "reason" not in result["disposition"] and "actor" not in result["disposition"]
    assert result["history"] == status["history"] and mail.read_bytes() == before


def test_orphan_close_requires_confirmation_and_a_shareable_reason(runtime):
    first, second = runtime.register("claude", "Sender"), runtime.register("codex", "Recipient")
    thread = runtime.open(first, second[0])
    runtime.retire(second)
    status = runtime.orphan_status(thread, first)
    command = (
        "thread",
        "orphan-close",
        thread,
        "--expect-history",
        status["history"],
        "--reason-file",
    )
    refused = runtime.call(*command, runtime.body, actor=first)
    assert refused.returncode != 0 and "--operator-confirmed" in refused.stderr
    for reason, diagnostic in (
        (" \n", "nonempty"),
        (first[1], "contains a registration credential"),
    ):
        runtime.body.write_text(reason)
        refused = runtime.call(*command, runtime.body, "--operator-confirmed", actor=first)
        if first[1] in refused.stdout or first[1] in refused.stderr:
            pytest.fail("Rejected disposition exposed a registration token", pytrace=False)
        assert refused.returncode != 0 and diagnostic in refused.stderr
        assert runtime.orphan_status(thread, first) == status
    refused = runtime.call(
        *command, runtime.body, "--operator-confirmed", "--abandoned-id", first[0], actor=first
    )
    assert refused.returncode != 0 and "exact idle thread participant" in refused.stderr


def test_corrupt_disposition_is_withheld_from_status_recovery_and_routing(runtime):
    first, second = runtime.register("claude", "Sender"), runtime.register("codex", "Recipient")
    replacement = runtime.register("codex", "Successor")
    thread = runtime.open(first, second[0])
    runtime.retire(second)
    history = runtime.orphan_status(thread, first)["history"]
    opened = runtime.successor(thread, first, replacement[0], history)
    assert opened.returncode == 0, opened.stderr
    disposition = json.loads(opened.stdout)["disposition"]
    key = hashlib.sha256(thread.encode()).hexdigest()
    path = runtime.home / "routing" / "threads" / f"{key}.json"
    stored = json.loads(path.read_bytes())
    sample = secrets.token_hex(16)
    corrupt = json.dumps({**stored, "credential": sample}).encode()
    path.write_bytes(corrupt)

    status = runtime.call("thread", "orphan-status", thread, "--json", actor=first)
    recovery = runtime.call(
        "thread",
        "recover",
        thread,
        "--transaction",
        disposition["id"],
        "--operator-confirmed",
        actor=first,
    )
    watch = runtime.call("watch", "--minutes", 0, actor=replacement)
    for result in (status, recovery, watch):
        if sample in result.stdout or sample in result.stderr:
            pytest.fail("Malformed disposition exposed a private field", pytrace=False)
    assert status.returncode != 0 and recovery.returncode != 0
    assert not any(json.loads(line)["event"] == "request" for line in watch.stdout.splitlines())
    if path.read_bytes() != corrupt:
        pytest.fail("Rejected operation changed the corrupt disposition", pytrace=False)


@pytest.mark.parametrize("bad_claim", ["legacy-token", "wrong-agent"])
def test_orphan_refuses_malformed_bare_claim_evidence(runtime, bad_claim):
    author = runtime.register("claude", "Sender")
    wrong_agent = runtime.register("claude", "Unrelated claimant")
    recipient = runtime.register("codex", "Recipient")
    thread = runtime.open(author, "codex")
    before = runtime.orphan_status(thread, author)["history"]
    if bad_claim == "legacy-token":
        contents = f"{recipient[0]} {recipient[1]} {utc()}\n"
    else:
        generation = hashlib.sha256(wrong_agent[1].encode()).hexdigest()
        contents = f"{wrong_agent[0]} {generation} 1 {utc()}\n"
    claim = runtime.write(f"messages/{thread}/claimed-by", contents.encode())
    queried = runtime.call("thread", "orphan-status", thread, "--json", actor=author)
    assert queried.returncode != 0 and "claim evidence" in queried.stderr
    refused = runtime.call(
        "thread",
        "orphan-close",
        thread,
        "--expect-history",
        before,
        "--operator-confirmed",
        "--reason-file",
        runtime.body,
        actor=author,
    )
    assert refused.returncode != 0 and "claim evidence" in refused.stderr
    if claim.read_bytes() != contents.encode():
        pytest.fail("Orphan operation changed invalid claim evidence", pytrace=False)
