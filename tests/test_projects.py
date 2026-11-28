"""MACP 2.0 repository ownership and active-agent contracts in isolated runtimes."""

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

CLI = [sys.executable, "-m", "macp.cli"]
LEGACY_SEAT = "owner: claude · switch 0 · since 2020-01-01T09:00:00Z\n".encode()
CRASH = 91
HOST_LOSS_DRIVER = """
import sys
from macp import cli

identities = iter([(1,), None])
cli.host_identity = lambda pid: next(identities, None)
cli.POLL_SECONDS = 0.01
sys.exit(cli.main())
"""


def crash_at(point):
    return f"""
import os
import sys
from macp import cli, projects

def checkpoint(label):
    if label == {point!r}:
        os._exit({CRASH})

projects._checkpoint = checkpoint
sys.exit(cli.main())
"""


def birthtime(value):
    return f"""
import sys
from macp import cli, projects

projects._birth_ns = lambda *_: {value!r}
sys.exit(cli.main())
"""


@dataclass(frozen=True)
class Session:
    address: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Command:
    code: int
    out: str
    err: str

    def success(self):
        assert self.code == 0, self.err or self.out
        return self.out

    def data(self):
        return json.loads(self.success())

    def refusal(self, *reasons):
        assert self.code != 0, self.out
        output = (self.err + self.out).lower()
        assert "traceback" not in output
        if reasons:
            assert any(reason.lower() in output for reason in reasons), output


def utc_before(seconds):
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Sandbox:
    def __init__(self, directory):
        self.directory = directory.resolve()
        self.home = self.directory / "runtime"
        self.home.mkdir()
        self.body = self.directory / "observation.md"
        self.body.write_text("Observed scratch repository work.\n")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(
            MACP_HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"
        )
        self.tokens = set()
        self.titles = {}
        self.claude = self.register("claude:alpha")
        self.codex = self.register("codex:alpha")

    def call(self, *args, actor=None, cwd=None, env=None, driver=None, registration_echo=None):
        command = CLI if driver is None else [sys.executable, "-c", driver]
        options = ["--as", actor.address, "--token", actor.token] if actor else []
        try:
            result = subprocess.run(
                [*command, *(str(item) for item in args), *options],
                cwd=cwd or self.directory,
                env={**self.env, **(env or {})},
                text=True,
                capture_output=True,
                timeout=16,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"Isolated MACP command {args[0]} timed out", pytrace=False)
        if result.returncode == CRASH:
            # The crashed process released its kernel lock. Age its orphan marker for recovery.
            marker = self.home / "agent-sessions" / ".lock"
            if marker.exists():
                old = time.time() - 30
                os.utime(marker, (old, old))
        if any(
            token in result.stderr
            or (
                token in result.stdout
                and not (
                    token == registration_echo
                    and result.returncode == 0
                    and result.stdout.strip() == token
                )
            )
            for token in self.tokens
        ):
            pytest.fail("CLI exposed a registration token", pytrace=False)
        return Command(result.returncode, result.stdout, result.stderr)

    def register(self, label, *, project=None):
        agent, name = label.split(":", 1)
        title = self.titles.get(label, name.replace("-", " "))
        options = ("--project", project) if project else ()
        issued = self.call("register", "--as", agent, "--title", title, "--json", *options).data()
        address, token = issued["address"], issued["token"]
        if not re.fullmatch(rf"{agent}:[a-f0-9]{{32}}", address) or not re.fullmatch(
            r"[a-f0-9]{32}", token
        ):
            pytest.fail("Registration did not return a 2.1 identity", pytrace=False)
        self.tokens.add(token)
        self.titles[address] = title
        return Session(address, token)

    def rotate_fixture_generation(self, actor):
        """Stage the same registered ID with a replacement generation to exercise old claims."""
        path = self.record_path(actor)
        record = json.loads(path.read_text())
        token = secrets.token_hex(16)
        started = (
            datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        )
        record.update(
            token=token,
            generation=hashlib.sha256(token.encode()).hexdigest(),
            started=started,
            liveness="1",
            **{"last-scan": started},
        )
        record.pop("host-ended", None)
        path.write_text(json.dumps(record) + "\n")
        self.tokens.add(token)
        return Session(actor.address, token)

    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *(str(item) for item in args)],
            cwd=cwd or self.directory,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=16,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def init(self, name, *, commit=False):
        project = self.directory / name
        project.mkdir()
        self.git("init", "--quiet", "--initial-branch=main", cwd=project)
        if commit:
            self.git(
                "-c",
                "user.name=MACP Scratch",
                "-c",
                "user.email=scratch@example.invalid",
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "Scratch baseline",
                cwd=project,
            )
        return project

    def repo(self, project, operation, *args, **options):
        return self.call("repo", operation, "--project", project, *args, **options)

    def status(self, project):
        return self.repo(project, "status", "--json").data()

    def mutate(self, project, actor, operation, *args, revision=None, **options):
        if revision is None:
            revision = self.status(project)["revision"]
        return self.repo(
            project, operation, *args, "--expect-revision", revision, actor=actor, **options
        )

    def active(self):
        return self.call("active", "status", "--json").data()

    def set_active(self, agent, *, actor=None, revision=None, **options):
        if revision is None:
            revision = self.active()["revision"]
        return self.call(
            "active",
            "set",
            "--agent",
            agent,
            "--expect-revision",
            revision,
            "--operator-confirmed",
            actor=actor or self.claude,
            **options,
        )

    def claim(self, project, actor=None, **options):
        return self.mutate(project, actor or self.claude, "claim", **options)

    def release(self, project, actor=None, target=None, **options):
        return self.mutate(
            project,
            actor or self.claude,
            "release",
            "--to",
            (target or self.codex).address,
            **options,
        )

    def take(self, project, method, actor=None, *args, **options):
        return self.mutate(
            project,
            actor or self.codex,
            "take",
            "--method",
            method,
            "--operator-confirmed",
            *args,
            **options,
        )

    def record_path(self, actor):
        slot = actor.address.replace(":", "-", 1) + ".json"
        path = self.home / "agent-sessions" / "2.1" / slot
        if json.loads(path.read_text()).get("token") != actor.token:
            pytest.fail("Fixture does not hold the current registration", pytrace=False)
        return path

    def age_registration(self, actor, *, instant=None):
        path = self.record_path(actor)
        older = instant or utc_before(7200)
        record = json.loads(path.read_text())
        record.update(started=older, **{"last-scan": older})
        path.write_text(json.dumps(record) + "\n")

    def watch(self, actor, *args, **options):
        result = self.call("watch", *args, actor=actor, **options)
        return result.code, [json.loads(line) for line in result.out.splitlines()]

    def open(self, actor, target, *args, cwd=None):
        thread = (
            self.call(
                "open",
                "--to",
                target,
                "--topic",
                "scratch-review",
                "--body-file",
                self.body,
                *args,
                actor=actor,
                cwd=cwd,
            )
            .success()
            .strip()
        )
        (request,) = (self.home / "messages" / thread).glob("*.md")
        return thread, request.name

    def recover(self, actor, transaction, project=None):
        if isinstance(transaction, dict):
            transaction = transaction["id"]
        options = ("--transaction", transaction, "--operator-confirmed")
        if project is None:
            return self.call("active", "recover", *options, actor=actor)
        return self.repo(project, "recover", *options, actor=actor)

    def ownership_path(self, project):
        key = self.status(project)["project"]
        return self.home / "projects" / key / "ownership.json"

    def migrate(self, **options):
        return self.call(
            "migrate",
            "--expect-revision",
            0,
            "--operator-confirmed",
            actor=self.claude,
            **options,
        )


def claim_addresses(status):
    return {claim["address"] for claim in status["claims"]}


def assert_no_repository(result):
    if result.code:
        result.refusal("repository")
    else:
        status = result.data()
        assert status["project"] is None and status["owner"] is None


@pytest.fixture
def runtime(tmp_path):
    return Sandbox(tmp_path)


def concurrent(first, second):
    gate = Barrier(2)

    def run(command):
        gate.wait(timeout=5)
        return command()

    with ThreadPoolExecutor(max_workers=2) as executor:
        a = executor.submit(run, first)
        b = executor.submit(run, second)
        return a.result(timeout=20), b.result(timeout=20)


def test_repository_identity_distinguishes_clone_submodule_and_non_repository(runtime):
    primary = runtime.init("primary", commit=True)
    module = runtime.init("module", commit=True)
    linked = runtime.directory / "linked"
    clone = runtime.directory / "clone"
    alias = runtime.directory / "alias"
    runtime.git("worktree", "add", "--quiet", "-b", "alternate", linked, cwd=primary)
    runtime.git("clone", "--quiet", "--", primary, clone)
    runtime.git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "--quiet",
        module,
        "nested-module",
        cwd=primary,
    )
    alias.symlink_to(primary, target_is_directory=True)
    (linked / "child").mkdir()
    (primary / "child").mkdir()
    runtime.claim(primary).success()
    parcel = runtime.status(primary)
    assert parcel["owner"] == "claude"
    assert Path(parcel["common_dir"]) == (primary / ".git").resolve()

    for directory in (primary / "child", linked, linked / "child", alias, alias / "child"):
        status = runtime.status(directory)
        assert status["common_dir"] == parcel["common_dir"]
        assert status["project"] == parcel["project"]
        assert status["revision"] == parcel["revision"]
        assert status["owner"] == parcel["owner"]

    distinct = [runtime.status(path) for path in (clone, primary / "nested-module", module)]
    assert all(status["owner"] is None for status in distinct)
    assert all(status["common_dir"] != parcel["common_dir"] for status in distinct)
    assert len({status["common_dir"] for status in distinct}) == len(distinct)
    assert_no_repository(runtime.call("repo", "status", "--json", cwd=runtime.directory))
    runtime.call("repo", "claim", "--expect-revision", 0, actor=runtime.claude).refusal(
        "repository"
    )
    who = runtime.call("who", "--json", "--as", runtime.claude.address).data()
    assert who["active"]["active_agent"] is None
    assert who["repo"]["project"] is None and who["repo"]["owner"] is None


def test_discovery_cannot_be_redirected_by_inherited_git_environment(runtime):
    first = runtime.init("first")
    second = runtime.init("second")
    runtime.claim(first).success()
    inherited = {
        "GIT_DIR": str(first / ".git"),
        "GIT_WORK_TREE": str(first),
        "GIT_COMMON_DIR": str(first / ".git"),
    }
    status = runtime.call("repo", "status", "--json", cwd=second, env=inherited).data()
    assert status["owner"] is None
    assert Path(status["common_dir"]) == (second / ".git").resolve()
    assert_no_repository(runtime.call("repo", "status", "--json", env=inherited))


@pytest.mark.parametrize("change", ["moved", "replaced"])
def test_existing_identity_drift_requires_operator_reconciliation(runtime, change):
    project = runtime.init("working")
    runtime.claim(project).success()
    before = runtime.status(project)
    moved = runtime.directory / "moved"
    project.rename(moved)
    if change == "replaced":
        project = runtime.init("working")
    else:
        project = moved
    refused = runtime.repo(
        project, "claim", "--expect-revision", before["revision"], actor=runtime.codex
    )
    refused.refusal("reconcile", "identity", "moved", "changed")
    records = list((runtime.home / "projects").glob("*/ownership.json"))
    assert len(records) == 1


def test_read_only_status_and_who_never_claim_an_unowned_project(runtime):
    project = runtime.init("unclaimed")
    before = runtime.status(project)
    assert before["owner"] is None and before["revision"] == 0
    output = runtime.call("who", "--as", runtime.claude.address, cwd=project).success().lower()
    assert "active" in output and "repo" in output
    assert runtime.status(project) == before
    assert not list((runtime.home / "projects").glob("*/ownership.json"))


def test_project_registration_and_linked_message_do_not_allocate_ownership(runtime):
    project = runtime.init("link-without-owning")
    before = runtime.status(project)
    sender = runtime.register("claude:reviewer", project=project)
    thread, message = runtime.open(sender, runtime.codex.address, cwd=project)
    opening = (runtime.home / "messages" / thread / message).read_text()
    assert f"Project: {before['project']}\n" in opening
    assert runtime.status(project) == before
    assert not list((runtime.home / "projects").glob("*/ownership.json"))


def test_read_only_checks_can_run_while_another_reader_holds_the_registry_lock(runtime):
    project = runtime.init("shared-status")
    runtime.claim(project).success()
    active, repository = runtime.active(), runtime.status(project)
    paths = sorted(path.relative_to(runtime.home) for path in runtime.home.rglob("*"))
    guard = os.open(runtime.home / "agent-sessions", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(guard, fcntl.LOCK_SH)
        assert runtime.active() == active
        assert runtime.status(project) == repository
        who = runtime.call("who", "--as", runtime.claude.address, cwd=project).success().lower()
        assert "claude" in who
    finally:
        os.close(guard)
    assert sorted(path.relative_to(runtime.home) for path in runtime.home.rglob("*")) == paths


def test_concurrent_first_work_claim_has_one_owner_and_one_revision(runtime):
    project = runtime.init("race")
    a, b = concurrent(
        lambda: runtime.claim(project, runtime.claude, revision=0),
        lambda: runtime.claim(project, runtime.codex, revision=0),
    )
    assert sorted(result.code == 0 for result in (a, b)) == [False, True]
    final = runtime.status(project)
    assert final["owner"] == ("claude" if a.code == 0 else "codex")
    assert final["revision"] == 1
    assert final["pending"] is None
    (b if a.code == 0 else a).refusal("owner", "revision", "claimed")


def test_active_agent_and_projects_have_independent_authority_and_revisions(runtime):
    first = runtime.init("one")
    second = runtime.init("two")
    runtime.claim(first).success()
    runtime.claim(second, runtime.codex).success()
    projects = [runtime.status(path) for path in (first, second)]
    initial = runtime.active()
    runtime.set_active("codex", actor=runtime.claude).success()
    active = runtime.active()
    assert active["active_agent"] == "codex"
    assert active["revision"] == initial["revision"] + 1
    assert [runtime.status(path) for path in (first, second)] == projects

    runtime.mutate(first, runtime.claude, "activity", "--operation", "commit").success()
    runtime.mutate(first, runtime.codex, "activity", "--operation", "commit").refusal(
        "owner", "claim", "read-only"
    )
    runtime.set_active("claude", actor=runtime.codex, revision=initial["revision"]).refusal(
        "revision"
    )
    assert runtime.active() == active
    assert [runtime.status(path)["owner"] for path in (first, second)] == ["claude", "codex"]


def test_cooperative_handover_changes_one_repo_and_preserves_its_worktree(runtime):
    first = runtime.init("handover", commit=True)
    second = runtime.init("kept")
    note = first / "notes.md"
    note.write_bytes(b"Observed scratch work retained.\r\n")
    runtime.git("remote", "add", "origin", "https://example.invalid/scratch", cwd=first)
    git_before = (
        runtime.git("show-ref", cwd=first),
        runtime.git("status", "--porcelain", cwd=first),
        runtime.git("remote", "-v", cwd=first),
    )
    runtime.claim(first).success()
    runtime.claim(second).success()
    both = [runtime.status(path) for path in (first, second)]
    active_before = runtime.active()
    assert all(claim_addresses(status) == {runtime.claude.address} for status in both)

    runtime.mutate(
        first, runtime.claude, "release", "--to", runtime.codex.address, "--handover", "notes.md"
    ).success()
    offered = runtime.status(first)
    assert offered["revision"] == both[0]["revision"] + 1
    assert offered["owner"] == "claude"
    assert offered["release"]["status"] == "offered"
    assert offered["release"]["to"] == runtime.codex.address
    assert offered["release"]["handover"] == "notes.md"
    assert not claim_addresses(offered)
    runtime.mutate(first, runtime.claude, "activity").refusal("released", "claim", "release")
    runtime.take(first, "cooperative").success()
    accepted = runtime.status(first)
    assert accepted["owner"] == "codex"
    assert accepted["revision"] == offered["revision"] + 1
    assert accepted["release"] is None
    assert runtime.status(second) == both[1]
    assert runtime.active() == active_before
    runtime.claim(first, runtime.codex).success()
    runtime.mutate(first, runtime.codex, "activity").success()
    runtime.mutate(second, runtime.claude, "activity").success()
    assert note.read_bytes() == b"Observed scratch work retained.\r\n"
    assert git_before == (
        runtime.git("show-ref", cwd=first),
        runtime.git("status", "--porcelain", cwd=first),
        runtime.git("remote", "-v", cwd=first),
    )


def test_release_requires_only_owner_claim_and_exact_incoming_registration(runtime):
    project = runtime.init("cooperative-guards")
    parallel = runtime.register("claude:second")
    wrong_target = runtime.register("codex:wrong")
    runtime.claim(project).success()
    runtime.claim(project, parallel).success()
    before = runtime.status(project)
    assert claim_addresses(before) == {runtime.claude.address, parallel.address}
    runtime.release(project).refusal("competing", "claim")
    runtime.release(project, actor=runtime.codex, target=runtime.claude).refusal("owner", "claim")
    assert runtime.status(project) == before

    runtime.mutate(project, parallel, "unclaim").success()
    runtime.release(project, target=parallel).refusal("agent", "incoming", "recipient")
    runtime.release(project).success()
    offered = runtime.status(project)
    runtime.take(project, "cooperative", wrong_target).refusal("target", "release", "registration")
    runtime.take(project, "cooperative", revision=offered["revision"] - 1).refusal("revision")
    assert runtime.status(project) == offered
    runtime.take(project, "cooperative").success()


def test_take_and_cancel_race_commits_one_revision(runtime):
    project = runtime.init("release-race")
    runtime.claim(project).success()
    runtime.release(project).success()
    revision = runtime.status(project)["revision"]
    take, cancel = concurrent(
        lambda: runtime.take(project, "cooperative", revision=revision),
        lambda: runtime.mutate(project, runtime.claude, "cancel-release", revision=revision),
    )
    assert sorted(result.code == 0 for result in (take, cancel)) == [False, True]
    after = runtime.status(project)
    assert after["revision"] == revision + 1
    assert after["owner"] == ("codex" if take.code == 0 else "claude")
    assert after["release"] is None


@pytest.mark.parametrize("loss", ["stale", "displaced", "host"])
def test_release_lapses_notifies_outgoing_and_cannot_be_revived(runtime, loss):
    project = runtime.init("released")
    unrelated = runtime.init("unrelated")
    runtime.claim(project).success()
    runtime.claim(unrelated).success()
    runtime.release(project).success()
    offered = runtime.status(project)
    other = runtime.status(unrelated)

    if loss == "stale":
        runtime.age_registration(runtime.codex)
    elif loss == "displaced":
        incoming = runtime.rotate_fixture_generation(runtime.codex)
    else:
        code, events = runtime.watch(runtime.codex, "--host-pid", 1234, driver=HOST_LOSS_DRIVER)
        assert code == 4 and events[-1]["event"] == "host-exited"

    status = runtime.status(project)
    assert status["release"]["status"] == "lapsed"
    assert status["revision"] == offered["revision"]
    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 0
    notice = [event for event in events if event["event"] == "release-lapsed"]
    assert len(notice) == 1 and notice[0]["project"] == status["project"]
    if loss == "stale":
        runtime.call("register", actor=runtime.codex).success()
        incoming = runtime.codex
    elif loss == "host":
        runtime.call("register", actor=runtime.codex).refusal("host", "generation", "displaced")
        incoming = runtime.register(runtime.codex.address)
    runtime.take(project, "cooperative", incoming).refusal("release", "lapsed", "revision")
    runtime.claim(project).success()
    assert runtime.status(project)["owner"] == "claude"
    assert runtime.status(project)["release"] is None
    assert runtime.status(unrelated) == other


@pytest.mark.parametrize("ending", ["stale", "unregister", "displaced", "host"])
def test_claim_ends_when_named_registration_loses_liveness(runtime, ending):
    project = runtime.init("claim-liveness")
    runtime.claim(project).success()
    original = runtime.status(project)
    assert claim_addresses(original) == {runtime.claude.address}
    if ending == "stale":
        age_writer(runtime, project, seconds=7200)
    elif ending == "unregister":
        runtime.call("unregister", actor=runtime.claude).success()
    elif ending == "displaced":
        returned = runtime.rotate_fixture_generation(runtime.claude)
    else:
        code, events = runtime.watch(runtime.claude, "--host-pid", 1234, driver=HOST_LOSS_DRIVER)
        assert code == 4 and events[-1]["event"] == "host-exited"

    lost = runtime.status(project)
    assert lost["owner"] == "claude"
    assert lost["revision"] == original["revision"]
    assert not claim_addresses(lost)
    if ending == "stale":
        returned = runtime.claude
        code, _ = runtime.watch(returned, "--minutes", 0)
        assert code == 0
    elif ending in {"unregister", "host"}:
        returned = runtime.register(runtime.claude.address)
    assert not claim_addresses(runtime.status(project))
    runtime.claim(project, returned).success()
    assert claim_addresses(runtime.status(project)) == {returned.address}


def test_one_shot_and_timeout_leave_the_original_claim_intact(runtime):
    project = runtime.init("kept-live")
    runtime.claim(project).success()
    held = runtime.status(project)["claims"]
    runtime.open(runtime.codex, runtime.claude.address, "--global")
    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 0 and any(event["event"] == "request" for event in events)
    code, events = runtime.watch(runtime.claude, "--until-event", "--minutes", 0)
    assert code == 124 and events[-1]["event"] == "timeout"
    assert runtime.status(project)["claims"] == held


def activity_file(runtime, project, actor):
    key = runtime.status(project)["project"]
    generation = hashlib.sha256(actor.token.encode()).hexdigest()
    return runtime.home / "projects" / key / "activity" / f"{generation}.json"


def age_writer(runtime, project, actor=None, *, other_projects=(), seconds=120):
    actor = actor or runtime.claude
    markers = [activity_file(runtime, path, actor) for path in (project, *other_projects)]
    older = utc_before(seconds)
    runtime.age_registration(actor, instant=older)
    for marker in markers:
        contents = json.loads(marker.read_bytes())
        contents["at"] = older
        contents["started"] = older
        marker.write_text(json.dumps(contents) + "\n")


def stop_writer(runtime, project, *, other_projects=()):
    age_writer(runtime, project, other_projects=other_projects)
    return utc_before(30)


def stopped_take(runtime, project, cutoff, *args, method="direct", **options):
    return runtime.take(project, method, None, "--outgoing-stopped-at", cutoff, *args, **options)


@pytest.mark.parametrize("method", ["reconstruct", "direct"])
def test_stopped_writer_take_can_cover_exact_live_claim_in_target_project(runtime, method):
    target = runtime.init("take-me")
    other = runtime.init("leave-me")
    runtime.claim(target).success()
    runtime.claim(other).success()
    cutoff = stop_writer(runtime, target, other_projects=(other,))
    marker = activity_file(runtime, target, runtime.claude)
    original = marker.read_bytes()
    code, _ = runtime.watch(runtime.claude, "--minutes", 0)
    assert code == 0
    assert marker.read_bytes() == original
    runtime.mutate(other, runtime.claude, "activity", "--operation", "push").success()
    runtime.open(runtime.claude, runtime.codex.address, "--project", other)
    runtime.set_active("codex", actor=runtime.claude).success()
    other_before = runtime.status(other)
    active_before = runtime.active()
    before = runtime.status(target)
    notes = ("--handover", "notes/observed.md")

    refusal = stopped_take(runtime, target, cutoff, *notes, method=method)
    refusal.refusal(runtime.claude.address)
    stopped_take(
        runtime, target, cutoff, "--stopped-session", runtime.codex.address, *notes, method=method
    ).refusal("session", "outgoing", "claim")
    assert runtime.status(target) == before
    stopped_take(
        runtime,
        target,
        cutoff,
        "--stopped-session",
        runtime.claude.address,
        *notes,
        method=method,
    ).success()
    status = runtime.status(target)
    assert status["owner"] == "codex" and status["revision"] == before["revision"] + 1
    assert runtime.claude.address not in claim_addresses(status)
    assert runtime.status(other) == other_before
    assert runtime.active() == active_before


@pytest.mark.parametrize("cutoff", ["2024-04-31T00:00:00Z", "2024-04-30T00:00Z", "future"])
def test_stopped_writer_requires_valid_canonical_nonfuture_cutoff(runtime, cutoff):
    project = runtime.init("timestamp")
    runtime.claim(project).success()
    stop_writer(runtime, project)
    before = runtime.status(project)
    if cutoff == "future":
        cutoff = utc_before(-3600)
    stopped_take(runtime, project, cutoff).refusal("utc", "future", "timestamp")
    assert runtime.status(project) == before


@pytest.mark.parametrize("operation", ["protected-write", "linked-ack", "registration"])
def test_later_nonwatch_scoped_activity_cannot_be_overridden(runtime, operation):
    project = runtime.init("protected")
    other = runtime.init("irrelevant-cwd")
    runtime.claim(project).success()
    cutoff = stop_writer(runtime, project)
    blocker = runtime.claude
    if operation == "protected-write":
        runtime.mutate(project, runtime.claude, "activity", "--operation", "deploy").success()
    elif operation == "linked-ack":
        thread, message = runtime.open(runtime.codex, runtime.claude.address, "--project", project)
        raw = (runtime.home / "messages" / thread / message).read_text()
        assert f"Project: {runtime.status(project)['project']}\n" in raw
        runtime.call(
            "ack", thread, "--re", message, "--text", "Read", cwd=other, actor=runtime.claude
        ).success()
    else:
        blocker = runtime.register("claude:later", project=project)
    before = runtime.status(project)
    refusal = stopped_take(runtime, project, cutoff, "--stopped-session", runtime.claude.address)
    refusal.refusal(blocker.address)
    if blocker.token in refusal.err + refusal.out:
        pytest.fail("Stopped-writer refusal exposed a registration token", pytrace=False)
    assert runtime.status(project) == before


@pytest.mark.parametrize("method", ["direct", "reconstruct"])
def test_same_title_registration_in_another_project_does_not_block_transfer(runtime, method):
    target = runtime.init("stopped-claim")
    other = runtime.init("replacement-registration")
    runtime.claim(target).success()
    age_writer(runtime, target, seconds=7200)
    cutoff = utc_before(30)
    historical = activity_file(runtime, target, runtime.claude)
    original = historical.read_bytes()

    replacement = runtime.register(runtime.claude.address, project=other)
    if replacement.token == runtime.claude.token:
        pytest.fail("Replacement kept the previous registration generation", pytrace=False)
    assert not activity_file(runtime, target, replacement).exists()
    assert activity_file(runtime, other, replacement).is_file()
    before = runtime.status(target)
    unrelated = runtime.status(other)
    assert before["owner"] == "claude" and before["claims"] == []

    stopped_take(
        runtime, target, cutoff, "--handover", "notes/observed.md", method=method
    ).success()
    after = runtime.status(target)
    assert after["owner"] == "codex" and after["revision"] == before["revision"] + 1
    assert historical.read_bytes() == original
    assert runtime.status(other) == unrelated


@pytest.mark.parametrize("unregister", [False, True], ids=["registered", "unregistered"])
def test_same_title_registration_in_target_project_leaves_durable_blocker(runtime, unregister):
    target = runtime.init("replacement-in-target")
    runtime.claim(target).success()
    age_writer(runtime, target, seconds=7200)
    cutoff = utc_before(30)
    replacement = runtime.register(runtime.claude.address, project=target)
    if replacement.token == runtime.claude.token:
        pytest.fail("Replacement kept the previous registration generation", pytrace=False)
    evidence = activity_file(runtime, target, replacement)
    recorded = evidence.read_bytes()
    if unregister:
        runtime.call("unregister", actor=replacement).success()
    before = runtime.status(target)
    assert before["owner"] == "claude" and before["claims"] == []

    outcome = stopped_take(runtime, target, cutoff)
    outcome.refusal(replacement.address)
    assert evidence.read_bytes() == recorded
    assert runtime.status(target) == before


def test_latest_global_message_does_not_become_repository_activity(runtime):
    project = runtime.init("global-message-isolation")
    runtime.claim(project).success()
    cutoff = stop_writer(runtime, project)
    marker = activity_file(runtime, project, runtime.claude)
    original = marker.read_bytes()
    thread, message = runtime.open(runtime.claude, runtime.codex.address, "--global", cwd=project)
    raw = (runtime.home / "messages" / thread / message).read_text()
    assert "Project:" not in raw
    assert marker.read_bytes() == original
    stopped_take(runtime, project, cutoff, "--stopped-session", runtime.claude.address).success()
    assert runtime.status(project)["owner"] == "codex"


def test_corrupt_scoped_activity_refuses_take_and_leaves_other_owner_operational(runtime):
    project = runtime.init("damaged-activity")
    other = runtime.init("good-activity")
    runtime.claim(project).success()
    runtime.claim(other, runtime.codex).success()
    cutoff = stop_writer(runtime, project)
    activity = activity_file(runtime, project, runtime.claude)
    damaged = b"Damaged scope evidence remains for the operator.\n"
    activity.write_bytes(damaged)

    stopped_take(
        runtime, project, cutoff, "--stopped-session", runtime.claude.address, revision=1
    ).refusal("activity", activity.name)
    assert activity.read_bytes() == damaged
    assert runtime.status(other)["owner"] == "codex"
    runtime.mutate(other, runtime.codex, "activity").success()
    assert runtime.status(project)["owner"] != "codex"


@pytest.mark.parametrize(
    "point",
    [
        "before-prepare",
        "after-prepare",
        "after-write:active-agent.json",
        "before-clear",
        "after-clear",
    ],
)
def test_active_agent_crash_recovers_independently_of_repository_writes(runtime, point):
    project = runtime.init("during-active-recovery")
    runtime.claim(project).success()
    project_before = runtime.status(project)
    before = runtime.active()
    crashed = runtime.set_active("codex", driver=crash_at(point))
    assert crashed.code == CRASH, (point, crashed.out, crashed.err)
    interrupted = runtime.active()
    assert runtime.status(project) == project_before
    if point == "before-prepare":
        assert interrupted == before
        runtime.set_active("codex").success()
    elif point != "after-clear":
        assert interrupted["pending"]
        runtime.set_active("claude").refusal("pending", "recovery")
        runtime.recover(runtime.codex, interrupted["pending"]).refusal(
            "actor", "role", "registration"
        )
        runtime.mutate(project, runtime.claude, "activity", "--operation", "commit").success()
        runtime.recover(runtime.claude, interrupted["pending"]).success()
        runtime.recover(runtime.claude, interrupted["pending"]).success()
    final = runtime.active()
    assert final["active_agent"] == "codex"
    assert final["revision"] == before["revision"] + 1
    assert final["pending"] is None
    runtime.set_active("codex", revision=before["revision"]).success()
    assert runtime.active() == final
    assert runtime.status(project) == project_before


@pytest.mark.parametrize(
    "point",
    ["before-prepare", "after-prepare", "ownership", "before-clear", "after-clear"],
)
def test_project_take_crash_recovers_same_journal_and_only_one_owner(runtime, point):
    project = runtime.init("take-crash")
    other = runtime.init("other")
    runtime.claim(project).success()
    runtime.claim(other).success()
    runtime.release(project).success()
    original = runtime.status(project)
    other_before = runtime.status(other)
    active_before = runtime.active()
    if point == "ownership":
        point = f"after-write:projects/{original['project']}/ownership.json"
    crashed = runtime.take(project, "cooperative", driver=crash_at(point))
    assert crashed.code == CRASH, (point, crashed.out, crashed.err)
    interrupted = runtime.status(project)
    if point == "before-prepare":
        assert interrupted == original
        runtime.take(project, "cooperative").success()
    elif point != "after-clear":
        assert interrupted["pending"]
        runtime.mutate(project, runtime.claude, "cancel-release").refusal("pending", "recovery")
        runtime.claim(other).success()
        runtime.recover(runtime.claude, interrupted["pending"], project).refusal(
            "actor", "role", "registration"
        )
        runtime.recover(runtime.codex, interrupted["pending"], project).success()
        runtime.recover(runtime.codex, interrupted["pending"], project).success()

    final = runtime.status(project)
    assert final["owner"] == "codex"
    assert final["revision"] == original["revision"] + 1
    assert final["release"] is None and final["pending"] is None
    runtime.take(project, "cooperative", revision=original["revision"]).success()
    assert runtime.status(project) == final
    assert runtime.status(other) == other_before
    assert runtime.active() == active_before


@pytest.mark.parametrize("artifact", ["identity", "claim"])
def test_first_claim_replays_complete_identity_and_claim_publication(runtime, artifact):
    project = runtime.init("partially-claimed")
    before = runtime.status(project)
    base = f"projects/{before['project']}"
    generation = hashlib.sha256(runtime.claude.token.encode()).hexdigest()
    path = f"{base}/identity.json" if artifact == "identity" else f"{base}/claims/{generation}.json"
    stopped = runtime.claim(project, driver=crash_at(f"after-write:{path}"))
    assert stopped.code == CRASH, (stopped.out, stopped.err)
    incomplete = runtime.status(project)
    assert incomplete["pending"]
    assert incomplete["revision"] == before["revision"]
    runtime.claim(project, runtime.codex, revision=before["revision"]).refusal("pending", "recover")
    runtime.recover(runtime.claude, incomplete["pending"], project).success()
    after = runtime.status(project)
    assert after["revision"] == 1 and after["owner"] == "claude"
    assert after["pending"] is None
    assert claim_addresses(after) == {runtime.claude.address}


def test_direct_take_recovers_after_retiring_the_outgoing_claim(runtime):
    project = runtime.init("direct-take-crash")
    runtime.claim(project).success()
    cutoff = stop_writer(runtime, project)
    before = runtime.status(project)
    generation = hashlib.sha256(runtime.claude.token.encode()).hexdigest()
    path = f"projects/{before['project']}/claims/{generation}.json"
    outcome = stopped_take(
        runtime,
        project,
        cutoff,
        "--stopped-session",
        runtime.claude.address,
        driver=crash_at(f"after-write:{path}"),
    )
    assert outcome.code == CRASH, (outcome.out, outcome.err)
    pending = runtime.status(project)["pending"]
    assert pending
    runtime.mutate(project, runtime.claude, "activity").refusal("pending", "recover")
    runtime.recover(runtime.codex, pending, project).success()
    final = runtime.status(project)
    assert final["pending"] is None and final["owner"] == "codex"
    assert final["revision"] == before["revision"] + 1
    assert runtime.claude.address not in claim_addresses(final)


def test_project_damage_is_scoped_and_pending_recovery_keeps_unknown_bytes(runtime):
    project = runtime.init("damaged")
    other = runtime.init("unrelated")
    runtime.claim(project).success()
    runtime.claim(other, runtime.codex).success()
    runtime.release(project).success()
    record = runtime.ownership_path(project)
    original = record.read_bytes()
    crashed = runtime.take(project, "cooperative", driver=crash_at("after-prepare"))
    assert crashed.code == CRASH
    pending = runtime.status(project)["pending"]
    damaged = b"Unexpected bytes in ownership record.\n"
    record.write_bytes(damaged)

    interrupted = runtime.status(project)
    assert interrupted["pending"] == pending
    assert any(
        word in interrupted["diagnostic"].lower() for word in ("ownership", "damaged", "malformed")
    )
    assert runtime.status(other)["owner"] == "codex"
    runtime.mutate(other, runtime.codex, "activity").success()
    runtime.set_active("claude").success()
    runtime.recover(runtime.codex, pending, project).refusal("third", "unexpected", "ownership")
    assert record.read_bytes() == damaged
    record.write_bytes(original)
    runtime.recover(runtime.codex, pending, project).success()
    assert runtime.status(project)["owner"] == "codex"
    assert runtime.status(project)["pending"] is None


def legacy_evidence(runtime, version):
    files = {
        "seat": LEGACY_SEAT,
        "roster": (f"ALPHA | {runtime.directory} | claude: normal | codex: normal\n").encode(),
        "handover/ALPHA.md": b"No active switch. Preserve these notes.\r\n",
    }
    if version == "1.3":
        files["switches/control.json"] = json.dumps(
            {
                "revision": 3,
                "high_water": 1,
                "current": None,
                "seat": LEGACY_SEAT.decode(),
                "last_intent": "a" * 64,
                "last_id": "b" * 32,
                "last_actor": {
                    "address": "claude:historical",
                    "seat": "ALPHA",
                    "generation": "c" * 64,
                },
            }
        ).encode()
    for name, data in files.items():
        target = runtime.home / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return files


@pytest.mark.parametrize("version", ["1.0", "1.3"])
def test_legacy_migration_preserves_evidence_and_defaults_without_scanning_projects(
    runtime, version
):
    project = runtime.init("preexisting")
    old = legacy_evidence(runtime, version)
    legacy_message = (
        "From: claude\nTo: codex\nRe: —\nComplete: true\n"
        "Sent: 2030-01-01T20:50:00Z\n\nLegacy request.\n"
    ).encode()
    thread = "20300101T205000Z-claude-to-codex-old-review"
    note = runtime.home / "messages" / thread / "20300101T205000Z-claude-1.md"
    note.parent.mkdir(parents=True)
    note.write_bytes(legacy_message)
    runtime.migrate().success()
    assert not list((runtime.home / "projects").glob("*/ownership.json"))
    assert runtime.active()["active_agent"] == "claude"
    archive = runtime.home / "legacy"
    for name in ("roster", "handover/ALPHA.md"):
        assert (archive / name).read_bytes() == old[name]
    assert note.read_bytes() == legacy_message
    code, events = runtime.watch(runtime.codex, "--minutes", 0)
    assert code == 0
    assert not any(item.get("thread") == thread for item in events)

    unknown_birth = birthtime(None)
    status = runtime.repo(project, "status", "--json", driver=unknown_birth).data()
    assert status["owner"] == "claude" and status["owner_source"] == "legacy"
    runtime.claim(project, runtime.codex, revision=0, driver=unknown_birth).refusal(
        "owner", "legacy"
    )
    runtime.set_active("codex").success()
    assert runtime.repo(project, "status", "--json", driver=unknown_birth).data() == status
    runtime.claim(project, revision=0, driver=unknown_birth).success()
    assert runtime.status(project)["owner_source"] == "recorded"

    fresh = runtime.init("new")
    observed_birth = birthtime(time.time_ns())
    assert runtime.repo(fresh, "status", "--json", driver=observed_birth).data()["owner"] is None
    runtime.claim(fresh, runtime.codex, revision=0, driver=observed_birth).success()
    assert runtime.repo(fresh, "status", "--json", driver=observed_birth).data()["owner"] == "codex"

    explicit = runtime.init("unknown-age")
    runtime.mutate(
        explicit, runtime.codex, "claim", "--new-repo", revision=0, driver=unknown_birth
    ).refusal("confirm")
    runtime.mutate(
        explicit,
        runtime.codex,
        "claim",
        "--new-repo",
        "--operator-confirmed",
        revision=0,
        driver=unknown_birth,
    ).success()
    assert runtime.status(explicit)["owner"] == "codex"


@pytest.mark.parametrize("legacy_state", ["releasing", "pending"])
def test_migration_refuses_in_flight_legacy_evidence_without_altering_it(runtime, legacy_state):
    legacy_evidence(runtime, "1.3")
    if legacy_state == "releasing":
        target = runtime.home / "seat"
        original = "releasing: claude -> codex · switch 1 · coordinator ALPHA\n".encode()
    else:
        target = runtime.home / "switches" / "pending" / "manifest.json"
        target.parent.mkdir()
        original = b"Legacy pending evidence remains available for reconciliation.\n"
    target.write_bytes(original)
    runtime.migrate().refusal("pending", "legacy", "in-flight", "stable")
    assert target.read_bytes() == original
    assert not (runtime.home / "migration.json").exists()


def test_legacy_seat_commands_are_retired_after_explicit_migration(runtime):
    legacy_evidence(runtime, "1.0")
    runtime.migrate().success()
    runtime.call("seat", "release", actor=runtime.claude).refusal("retired", "invalid choice")
    runtime.call("handover", "write", actor=runtime.claude).refusal("retired", "invalid choice")
    assert runtime.active()["active_agent"] == "claude"


@pytest.mark.parametrize("damage", ["control-seat", "high-water", "handover-symlink"])
def test_migration_refuses_inconsistent_or_unsafe_legacy_evidence(runtime, damage):
    evidence = legacy_evidence(runtime, "1.3")
    seat = runtime.home / "seat"
    control = runtime.home / "switches" / "control.json"
    former = runtime.home / "handover" / "ALPHA.md"
    if damage == "handover-symlink":
        saved = runtime.directory / "unrelated-note.md"
        saved.write_bytes(evidence["handover/ALPHA.md"])
        former.unlink()
        former.symlink_to(saved)
    else:
        data = json.loads(control.read_bytes())
        if damage == "control-seat":
            data["seat"] = data["seat"].replace("owner: claude", "owner: codex")
        else:
            data["seat"] = data["seat"].replace("switch 0", "switch 2")
            seat.write_text(data["seat"])
        control.write_text(json.dumps(data))

    seat_before, control_before = seat.read_bytes(), control.read_bytes()
    runtime.migrate().refusal("control.json", "legacy evidence", "symlink")
    assert seat.read_bytes() == seat_before and control.read_bytes() == control_before
    assert former.read_bytes() == evidence["handover/ALPHA.md"]
    assert former.is_symlink() == (damage == "handover-symlink")
    assert not (runtime.home / "active-agent.json").exists()
    assert not (runtime.home / "migration.json").exists()
    assert not (runtime.home / "legacy").exists()


@pytest.mark.parametrize("point", ["after-prepare", "after-write:migration.json"])
def test_migration_recovery_completes_the_same_archive(runtime, point):
    evidence = legacy_evidence(runtime, "1.0")
    assert runtime.migrate(driver=crash_at(point)).code == CRASH
    pending = runtime.active()["pending"]
    assert pending
    runtime.recover(runtime.claude, pending).success()
    assert runtime.active()["active_agent"] == "claude"
    assert runtime.active()["pending"] is None
    archive = runtime.home / "legacy"
    assert (archive / "roster").read_bytes() == evidence["roster"]
