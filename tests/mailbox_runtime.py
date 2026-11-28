"""Isolated CLI fixtures shared by messaging tests."""

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest

CLI = [sys.executable, "-m", "macp.cli"]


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
        self.claude = self.register("claude:alpha")
        self.codex = self.register("codex:alpha")

    def call(self, *args, actor=None, cwd=None, env=None):
        options = ["--as", actor.address, "--token", actor.token] if actor else []
        try:
            result = subprocess.run(
                [*CLI, *(str(item) for item in args), *options],
                cwd=cwd or self.directory,
                env={**self.env, **(env or {})},
                text=True,
                capture_output=True,
                timeout=16,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"Isolated MACP command {args[0]} timed out", pytrace=False)
        if any(token in result.stderr or token in result.stdout for token in self.tokens):
            pytest.fail("CLI exposed a registration token", pytrace=False)
        return Command(result.returncode, result.stdout, result.stderr)

    def register(self, label, *, cwd=None):
        agent, name = label.split(":", 1)
        title = name.replace("-", " ")
        issued = self.call("register", "--as", agent, "--title", title, "--json", cwd=cwd).data()
        address, token = issued["address"], issued["token"]
        if not re.fullmatch(rf"{agent}:[a-f0-9]{{32}}", address) or not re.fullmatch(
            r"[a-f0-9]{32}", token
        ):
            pytest.fail("Registration did not return a 2.1 identity", pytrace=False)
        self.tokens.add(token)
        return Session(address, token)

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


@pytest.fixture
def runtime(tmp_path):
    return Sandbox(tmp_path)
