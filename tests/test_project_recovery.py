"""Legacy migration and guarded recovery refuse inconsistent durable evidence."""

import base64
import hashlib
import json

import pytest
from test_projects import (
    CRASH,
    HOST_LOSS_DRIVER,
    LEGACY_SEAT,
    age_writer,
    crash_at,
    legacy_evidence,
)
from test_projects import runtime as runtime


def staged_path(runtime, scope):
    return runtime.home / "transactions" / scope / "pending" / "manifest.json"


def after_image(change):
    return json.loads(base64.b64decode(change["after"]["base64"]))


def replace_after(change, data):
    raw = json.dumps(data).encode()
    change["after"] = {
        "base64": base64.b64encode(raw).decode(),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


@pytest.mark.parametrize("manifest", ["matching", "missing", "wrong-owner", "wrong-switch"])
def test_migration_checks_current_guarded_switch_manifest(runtime, manifest):
    legacy_evidence(runtime, "1.3")
    committed = LEGACY_SEAT.replace(b"owner: claude", b"owner: codex").replace(
        b"switch 0", b"switch 1"
    )
    (runtime.home / "seat").write_bytes(committed)
    control = runtime.home / "switches" / "control.json"
    data = json.loads(control.read_bytes())
    data.update(current=1, seat=committed.decode())
    control.write_text(json.dumps(data))

    relative = "switches/1/manifest.json"
    directory = runtime.home / "switches" / "1"
    directory.mkdir()
    payload = json.dumps(
        {
            "number": 2 if manifest == "wrong-switch" else 1,
            "incoming": "claude" if manifest == "wrong-owner" else "codex",
            "outgoing": "claude",
            "previous_seat": LEGACY_SEAT.decode(),
        }
    ).encode()
    if manifest != "missing":
        (runtime.home / relative).write_bytes(payload)
    (directory / ".unpublished.tmp").write_bytes(b"Unpublished staging from 1.3\n")

    if manifest == "matching":
        adopted = runtime.migrate().data()
        assert adopted["active_agent"] == "codex" and adopted["revision"] == 1
        assert (runtime.home / "legacy" / relative).read_bytes() == payload
        assert not (runtime.home / "legacy" / "switches" / "1" / ".unpublished.tmp").exists()
        assert runtime.migrate().data() == adopted
    else:
        outcome = runtime.migrate()
        outcome.refusal(relative)
        assert (runtime.home / "seat").read_bytes() == committed
        assert runtime.active()["active_agent"] is None
        assert not (runtime.home / "migration.json").exists()


@pytest.mark.parametrize(
    ("damage", "diagnostic"),
    [
        ("missing-seat", "regular legacy seat"),
        ("invalid-date", "invalid UTC timestamp"),
        ("roster-directory", "unsafe legacy roster"),
        ("handover-file", "unsafe legacy evidence directory"),
    ],
)
def test_migration_refuses_invalid_legacy_owner_and_evidence_files(runtime, damage, diagnostic):
    legacy_evidence(runtime, "1.0")
    seat = runtime.home / "seat"
    if damage == "missing-seat":
        seat.unlink()
    elif damage == "invalid-date":
        seat.write_bytes(LEGACY_SEAT.replace(b"2020-01-01", b"2020-02-31"))
    elif damage == "roster-directory":
        roster = runtime.home / "roster"
        roster.unlink()
        roster.mkdir()
    else:
        handover = runtime.home / "handover"
        (handover / "ALPHA.md").unlink()
        handover.rmdir()
        handover.write_bytes(b"Unexpected file where a handover directory belongs\n")
    runtime.migrate().refusal(diagnostic)
    assert not (runtime.home / "legacy").exists()
    assert not (runtime.home / "migration.json").exists()
    assert not (runtime.home / "active-agent.json").exists()


def test_new_active_authority_prevents_later_legacy_adoption(runtime):
    adopted = runtime.set_active("codex").data()
    evidence = legacy_evidence(runtime, "1.0")
    runtime.migrate().refusal("active-agent record already exists")
    assert runtime.active() == adopted
    assert (runtime.home / "seat").read_bytes() == evidence["seat"]
    assert not (runtime.home / "migration.json").exists()


def test_migration_recovery_refuses_legacy_evidence_drift_and_retries_original(runtime):
    evidence = legacy_evidence(runtime, "1.0")
    assert runtime.migrate(driver=crash_at("after-prepare")).code == CRASH
    pending = runtime.active()["pending"]
    roster = runtime.home / "roster"
    changed = evidence["roster"].replace(b"codex: normal", b"codex: manual")
    roster.write_bytes(changed)
    runtime.recover(runtime.claude, pending).refusal("legacy evidence changed")
    assert roster.read_bytes() == changed
    assert not (runtime.home / "legacy").exists()

    roster.write_bytes(evidence["roster"])
    result = runtime.recover(runtime.claude, pending).data()
    assert result["active_agent"] == "claude" and result["pending"] is None
    assert runtime.recover(runtime.claude, pending).data() == result
    runtime.call(
        "migrate", "--expect-revision", 0, "--operator-confirmed", actor=runtime.codex
    ).refusal("already migrated")


@pytest.mark.parametrize("damage", ["missing-choice", "wrong-decision"])
def test_invalid_active_journal_evidence_blocks_recovery(runtime, damage):
    assert runtime.set_active("codex", driver=crash_at("after-prepare")).code == CRASH
    pending = runtime.active()["pending"]
    manifest = staged_path(runtime, "active")
    original = manifest.read_bytes()
    journal = json.loads(original)
    change = journal["changes"][0]
    if damage == "missing-choice":
        change["after"] = None
        diagnostic = "pending active-agent choice is missing"
    else:
        active = after_image(change)
        active["commit"]["id"] = "d" * 32
        replace_after(change, active)
        diagnostic = "active-agent records do not match"
    altered = json.dumps(journal).encode()
    manifest.write_bytes(altered)

    status = runtime.active()
    assert status["pending"] == pending and diagnostic in status["diagnostic"]
    runtime.recover(runtime.claude, pending).refusal(diagnostic)
    assert manifest.read_bytes() == altered
    assert not (runtime.home / "active-agent.json").exists()
    manifest.write_bytes(original)
    assert runtime.recover(runtime.claude, pending).data()["active_agent"] == "codex"


@pytest.mark.parametrize(
    ("artifact", "diagnostic"),
    [
        ("archived-roster", "missing archival or authority preimages"),
        ("active-agent", "pending legacy migration decisions disagree"),
    ],
)
def test_invalid_migration_journal_evidence_preserves_legacy_authority(
    runtime, artifact, diagnostic
):
    evidence = legacy_evidence(runtime, "1.0")
    assert runtime.migrate(driver=crash_at("after-prepare")).code == CRASH
    pending = runtime.active()["pending"]
    manifest = staged_path(runtime, "migration")
    original = manifest.read_bytes()
    journal = json.loads(original)
    changes = {change["path"]: change for change in journal["changes"]}
    if artifact == "archived-roster":
        changes["legacy/roster"]["after"] = None
    else:
        change = changes["active-agent.json"]
        active = after_image(change)
        active["agent"] = "codex"
        replace_after(change, active)
    altered = json.dumps(journal).encode()
    manifest.write_bytes(altered)

    assert diagnostic in runtime.active()["diagnostic"]
    runtime.recover(runtime.claude, pending).refusal(diagnostic)
    assert manifest.read_bytes() == altered
    assert (runtime.home / "seat").read_bytes() == evidence["seat"]
    manifest.write_bytes(original)
    assert runtime.recover(runtime.claude, pending).data()["active_agent"] == "claude"


@pytest.mark.parametrize("artifact", ["identity", "owner", "claim"])
def test_consistent_checksums_cannot_hide_wrong_repository_journal_semantics(runtime, artifact):
    project = runtime.init("interrupted-project")
    other = runtime.init("unrelated-project")
    runtime.claim(other, runtime.codex).success()
    status = runtime.status(project)
    key = status["project"]
    assert runtime.claim(project, driver=crash_at("after-prepare")).code == CRASH
    pending = runtime.status(project)["pending"]
    manifest = staged_path(runtime, f"repo-{key}")
    original = manifest.read_bytes()
    journal = json.loads(original)
    if artifact == "identity":
        change = journal["changes"][0]
        image = after_image(change)
        unrelated = runtime.status(other)
        image.update(key=unrelated["project"], common_dir=unrelated["common_dir"])
        diagnostic = "identity disagrees with its scope"
    elif artifact == "owner":
        change = journal["changes"][-1]
        image = after_image(change)
        image["commit"]["id"] = "d" * 32
        diagnostic = "owner does not match its intended decision"
    else:
        (change,) = [item for item in journal["changes"] if "/claims/" in item["path"]]
        image = after_image(change)
        image["actor"]["liveness"] += 1
        diagnostic = "intended claim disagrees"
    replace_after(change, image)
    manifest.write_text(json.dumps(journal))

    snapshot = runtime.status(project)
    assert snapshot["pending"] == pending and diagnostic in snapshot["diagnostic"]
    runtime.recover(runtime.claude, pending, project).refusal(diagnostic)
    runtime.mutate(other, runtime.codex, "activity").success()
    assert not runtime.ownership_path(project).exists()
    manifest.write_bytes(original)
    assert runtime.recover(runtime.claude, pending, project).data()["owner"] == "claude"


def test_repository_recovery_binds_transaction_id_and_original_git_directory(runtime):
    project = runtime.init("git-dir-replaced")
    wrong = "e" * 32
    runtime.recover(runtime.claude, wrong, project).refusal("no matching scoped transaction")
    assert runtime.claim(project, driver=crash_at("after-prepare")).code == CRASH
    status = runtime.status(project)
    pending = status["pending"]
    manifest = staged_path(runtime, f"repo-{status['project']}")
    original = manifest.read_bytes()
    runtime.recover(runtime.claude, wrong, project).refusal("does not match")

    git_dir = project / ".git"
    saved_git = runtime.directory / "original-git-directory"
    git_dir.rename(saved_git)
    runtime.git("init", "--quiet", cwd=project)
    runtime.recover(runtime.claude, pending, project).refusal("pending repository identity changed")
    assert manifest.read_bytes() == original
    assert not runtime.ownership_path(project).exists()

    git_dir.rename(runtime.directory / "replacement-git-directory")
    saved_git.rename(git_dir)
    assert runtime.recover(runtime.claude, pending, project).data()["owner"] == "claude"


def test_completion_receipt_cannot_be_rebound_to_another_registration(runtime):
    assert runtime.set_active("codex", driver=crash_at("before-clear")).code == CRASH
    pending = runtime.active()["pending"]
    receipt = runtime.home / "transactions" / "active" / "receipts" / f"{pending['id']}.json"
    original = receipt.read_bytes()
    rebound = json.loads(original)
    rebound["liveness"] += 1
    receipt.write_text(json.dumps(rebound))

    runtime.recover(runtime.claude, pending).refusal("completed transaction actor disagrees")
    assert runtime.active()["pending"] == pending
    receipt.write_bytes(original)
    recovered = runtime.recover(runtime.claude, pending).data()
    assert recovered["active_agent"] == "codex" and recovered["revision"] == 1


@pytest.mark.parametrize("recorder", ["host-ended", "stale", "live"])
def test_takeover_recovery_requires_recorded_actor_or_stopped_same_agent(runtime, recorder):
    project = runtime.init("takeover-with-replacement")
    runtime.claim(project).success()
    runtime.release(project).success()
    offered = runtime.status(project)
    stopped = runtime.take(project, "cooperative", driver=crash_at("after-prepare"))
    assert stopped.code == CRASH, (stopped.out, stopped.err)
    pending = runtime.status(project)["pending"]
    assert pending and pending["operation"] == "take"
    journal = staged_path(runtime, f"repo-{offered['project']}")
    original_journal = journal.read_bytes()
    ownership = runtime.ownership_path(project)
    original_owner = ownership.read_bytes()

    if recorder == "host-ended":
        code, events = runtime.watch(runtime.codex, "--host-pid", 1234, driver=HOST_LOSS_DRIVER)
        assert code == 4 and events[-1]["event"] == "host-exited"
        assert any(
            line.startswith("host-ended:")
            for line in runtime.record_path(runtime.codex).read_text().splitlines()
        )
    elif recorder == "stale":
        age_writer(runtime, project, runtime.codex, seconds=7200)

    replacement = runtime.register("codex:recovery")
    assert runtime.status(project)["pending"] == pending
    runtime.recover(runtime.claude, pending, project).refusal("actor", "registration", "agent")
    assert journal.read_bytes() == original_journal and ownership.read_bytes() == original_owner
    if recorder == "live":
        runtime.recover(replacement, pending, project).refusal("live", "recorded", "active")
        assert journal.read_bytes() == original_journal and ownership.read_bytes() == original_owner
        recovery_actor = runtime.codex
    else:
        recovery_actor = replacement

    recovered = runtime.recover(recovery_actor, pending, project).data()
    assert recovered["owner"] == "codex" and recovered["revision"] == offered["revision"] + 1
    assert recovered["release"] is None and recovered["pending"] is None
    assert not journal.exists()
    receipt = journal.parents[1] / "receipts" / f"{pending['id']}.json"
    assert json.loads(receipt.read_bytes()) == json.loads(original_journal)["actor"]
    assert runtime.recover(recovery_actor, pending, project).data() == recovered


def test_project_with_symlinked_claims_refuses_mutation_and_keeps_other_project_available(runtime):
    target = runtime.init("unsafe-claims")
    other = runtime.init("unrelated")
    runtime.set_active("claude").success()
    active = runtime.active()
    key = runtime.status(target)["project"]
    ledger = runtime.home / "projects" / key
    ledger.mkdir(parents=True)
    destination = runtime.directory / "outside-claims"
    destination.mkdir()
    sentinel = destination / ".retained"
    retained = b"Unrelated evidence outside the guarded ledger\n"
    sentinel.write_bytes(retained)
    link = ledger / "claims"
    link.symlink_to(destination, target_is_directory=True)

    status = runtime.status(target)
    assert status["owner"] is None and status["pending"] is None
    assert "symlink" in status["diagnostic"] and "claims" in status["diagnostic"]
    refusal = runtime.claim(target, revision=0)
    refusal.refusal("symlink")
    assert "claims" in refusal.err + refusal.out
    assert list(ledger.iterdir()) == [link] and link.is_symlink()
    assert not (runtime.home / "transactions" / f"repo-{key}").exists()
    assert list(destination.iterdir()) == [sentinel] and sentinel.read_bytes() == retained
    assert runtime.active() == active
    assert runtime.claim(other, runtime.codex).data()["owner"] == "codex"


def test_symlinked_transaction_directory_refuses_both_authority_scopes(runtime):
    project = runtime.init("unsafe-transactions")
    destination = runtime.directory / "outside-transactions"
    destination.mkdir()
    sentinel = destination / ".retained"
    retained = b"Unrelated evidence outside the transaction directory\n"
    sentinel.write_bytes(retained)
    link = runtime.home / "transactions"
    link.symlink_to(destination, target_is_directory=True)

    assert "transactions" in runtime.active()["diagnostic"]
    assert "transactions" in runtime.status(project)["diagnostic"]
    runtime.set_active("claude", revision=0).refusal("symlink")
    runtime.claim(project, revision=0).refusal("symlink")
    assert not (runtime.home / "active-agent.json").exists()
    assert not (runtime.home / "projects").exists()
    assert link.is_symlink()
    assert list(destination.iterdir()) == [sentinel] and sentinel.read_bytes() == retained


def test_recovered_expiry_only_notifies_after_its_repository_change_commits(runtime):
    project = runtime.init("lapsed-release-recovery")
    runtime.claim(project).success()
    runtime.release(project).success()
    runtime.age_registration(runtime.codex)
    assert runtime.status(project)["release"]["status"] == "lapsed"
    assert runtime.claim(project, driver=crash_at("after-prepare")).code == CRASH
    status = runtime.status(project)
    pending = status["pending"]
    manifest = staged_path(runtime, f"repo-{status['project']}")
    original = manifest.read_bytes()
    journal = json.loads(original)
    (change,) = [item for item in journal["changes"] if "/lapses/" in item["path"]]
    invalid = after_image(change)
    invalid["expired_at"] = "2020-01-01T00:00:00Z"
    replace_after(change, invalid)
    manifest.write_text(json.dumps(journal))
    runtime.recover(runtime.claude, pending, project).refusal("expiry predates the original offer")
    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 124 and [event["event"] for event in events] == ["timeout"]

    manifest.write_bytes(original)
    completed = runtime.recover(runtime.claude, pending, project).data()
    assert completed["owner"] == "claude" and completed["release"] is None
    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 0
    assert [(event["event"], event["project"]) for event in events] == [
        ("release-lapsed", completed["project"])
    ]
