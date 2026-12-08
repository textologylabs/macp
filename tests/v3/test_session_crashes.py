"""A real service, Host and child reconcile each crash boundary exactly once."""

import asyncio
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from session_crash_peer import config

from macpd.agentops.credentials import TOKEN_ENV
from macpd.agentops.private import begin
from macpd.api.service import Service
from macpd.sessions import manager as manager_module
from macpd.sessions.drivers.fake import FakeAdapter
from macpd.store.wire import WireError, forbidden
from macpd.store.workspace import bootstrap_workspace


@contextmanager
def short_directory():
    # The default pytest path can exceed the Unix socket limit. Keep the fixture
    # in a short, private directory inside the checkout during restricted runs.
    cache = Path.cwd() / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pc-", dir=cache) as folder:
        yield Path(folder)


@contextmanager
def supervisor(root, scenario):
    helper = Path(__file__).with_name("session_crash_peer.py")
    with subprocess.Popen(
        [sys.executable, "-B", str(helper), str(root), scenario],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 18)[0], "no ready message"
            line = process.stdout.readline()
            assert line, f"service exited before dispatch (status {process.poll()})"
            yield process, json.loads(line)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def assert_group_gone(group):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            # Darwin briefly retains an unsignalable group during reaping.
            pass
        time.sleep(0.02)
    pytest.fail("The test child's process group still exists")


def evidence(store, delivery):
    with store.condition:
        result = store.row(
            "SELECT state, failure, outcome_message FROM deliveries WHERE id = ?", delivery
        )
        facts = store.rows(
            "SELECT ordinal, fact, at FROM delivery_facts WHERE delivery = ? ORDER BY ordinal, fact",
            delivery,
        )
        ended = store.rows(
            "SELECT seq, payload FROM turn_events WHERE delivery = ? AND kind = 'ended'", delivery
        )
        cards = store.rows("SELECT state FROM permission_requests WHERE delivery = ?", delivery)
        messages = store.rows("SELECT id FROM messages ORDER BY id")
        attempts = store.rows("SELECT id FROM deliveries ORDER BY id")
        return (
            tuple(result),
            [tuple(f) for f in facts],
            [tuple(e) for e in ended],
            [c["state"] for c in cards],
            [m["id"] for m in messages],
            [a["id"] for a in attempts],
        )


@pytest.mark.parametrize(
    ("scenario", "state", "reason"),
    [
        ("kill-service", "failed", "service-restart"),
        ("die", "failed", "stream-invalid"),
        ("stop", "cancelled", "interrupted"),
        ("quit", "failed", "app-quit"),
    ],
)
def test_process_crash_and_recovery(scenario, state, reason):
    with short_directory() as root:
        with supervisor(root, scenario) as (process, ready):
            if scenario == "kill-service":
                process.kill()
            else:
                process.stdin.write("go\n")
                process.stdin.flush()
            status = process.wait(timeout=30)
            expected_status = -signal.SIGKILL if scenario == "kill-service" else 0
            assert status == expected_status

        workspace = bootstrap_workspace(root / "ws")
        previous = None
        for _ in range(2):
            with Service(workspace, sessions=config(root)) as service:
                assert_group_gone(ready["group"])
                current = evidence(service._store, ready["delivery"])
                result, facts, ended, cards, messages, attempts = current
                assert result == (state, reason, None)
                assert sum(ordinal == 0 and fact == state for ordinal, fact, _ in facts) == 1
                assert len(ended) == 1
                assert cards == ["cancelled"]
                assert len(messages) == 1
                assert attempts == [ready["delivery"]]
                if previous is not None:
                    assert current == previous
                previous = current


@pytest.mark.parametrize("failure", ["partial-open", "hung-close"])
def test_failed_open_reaps_child_and_revokes_binding(monkeypatch, failure):
    monkeypatch.setattr(manager_module, "QUIT_GRACE", timedelta(milliseconds=100))
    native = Path(__file__).with_name("session_crash_native.py").resolve()
    captured = []

    class OpeningDriver(FakeAdapter):
        async def open(self, spec):
            self.process = await self.host.launch(
                spec["id"],
                Path(sys.executable),
                ["-B", str(native), "hold"],
                cwd=spec["folder"],
                env={},
            )
            assert await self.process.read_stdout(1) == b"R"
            self.binding = self.host.agent_ops_server(spec["id"])["env"][TOKEN_ENV]
            if failure == "partial-open":
                raise OSError("Test failure after launch")
            return await super().open(spec)

        async def close(self, session, *, forget=False):
            self.closing = True
            await asyncio.sleep(8)
            raise AssertionError("Grace did not bound native close")

    def build(host):
        driver = OpeningDriver(host)
        captured.append(driver)
        return driver

    def authorize():
        if failure == "hung-close" and captured and hasattr(captured[0], "binding"):
            raise forbidden()

    with short_directory() as root:
        workspace = bootstrap_workspace(root / "ws")
        with Service(workspace, sessions=config(root, build)) as service:
            service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)
            owner = service._store.authenticate(workspace.human.token)
            before = time.monotonic()

            async def create(manager):
                return await manager.create(
                    owner,
                    endpoint="worker",
                    conversation="direct",
                    name="Opening peer",
                    folder=root,
                    connector="macp.claude-code",
                    authorize=authorize,
                )

            if failure == "partial-open":
                result = service._server.sessions.call(create)
                assert (result["state"], result["reason"]) == ("blocked", "launch-failed")
            else:
                with pytest.raises(WireError) as error:
                    service._server.sessions.call(create)
                assert error.value.code == "forbidden"
                assert captured[0].closing
            assert time.monotonic() - before < 4
            driver = captured[0]
            assert_group_gone(driver.process.pid)
            with service._store.condition, pytest.raises(WireError) as denied:
                begin(service._store, service._server.agent_credentials, driver.binding)
            assert denied.value.status == 401
