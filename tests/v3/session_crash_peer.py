"""Test service and native peer used only by the process-crash integration tests."""

import asyncio
import json
import sys
import time
from datetime import timedelta
from pathlib import Path

from macpd.api.service import Service
from macpd.sessions.drivers.fake import FakeAdapter
from macpd.sessions.runtime import SessionConfig
from macpd.store.workspace import bootstrap_workspace


class ChildDriver(FakeAdapter):
    async def deliver(self, session, delivery, sink):
        await super().deliver(session, delivery, sink)
        folder = session["spec"]["folder"]
        self.process = await self.host.launch(
            session["spec"]["id"],
            Path(sys.executable),
            ["-B", str(Path(__file__).with_name("session_crash_native.py").resolve())],
            cwd=folder,
            env={"PYTHONDONTWRITEBYTECODE": "1"},
        )
        await self.process.write((delivery["id"] + "\n").encode())
        if await self.process.read_stdout(1) != b"A":
            raise AssertionError("Child did not accept its delivery")
        await self.emit(delivery["id"], "accepted")
        if await self.process.read_stdout(1) != b"P":
            raise AssertionError("Child did not request permission")
        await self.permission(
            delivery["id"],
            "native-card",
            tool_call_id="call-1",
            tool="Read",
            summary="Read the test file",
            action="other",
            detail={"cwd": str(folder)},
            expires_at=self.host.now() + timedelta(minutes=5),
        )
        self.reader = asyncio.create_task(self.observe_exit(delivery["id"]))

    async def observe_exit(self, delivery_id):
        await self.process.wait()
        await self.die(delivery_id)

    async def interrupt(self, session, delivery_id):
        await self.process.write(b"interrupt\n")
        if await self.process.read_stdout(1) != b"I":
            raise AssertionError("Child missed its interrupt")
        return False


def config(root, driver=ChildDriver):
    return SessionConfig(scratch_root=root / "scratch", driver=driver, tick_seconds=0.05)


def supervise(root, scenario):
    workspace = bootstrap_workspace(root / "ws")
    drivers = []

    def make_driver(host):
        driver = ChildDriver(host)
        drivers.append(driver)
        return driver

    service = Service(workspace, sessions=config(root, make_driver))
    try:
        store = service._store
        runtime = service._server.sessions
        owner = store.authenticate(workspace.human.token)
        service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)
        session = runtime.call(
            lambda manager: manager.create(
                owner,
                endpoint="worker",
                conversation="direct",
                name="Crash peer",
                folder=root,
                connector="macp.claude-code",
            )
        )
        with store.condition:
            store.post(
                owner,
                {
                    "idempotencyKey": "request-1",
                    "intent": "ask",
                    "mentions": [],
                    "destination": {
                        "kind": "direct",
                        "conversationId": "direct",
                        "topicId": "topic",
                    },
                    "body": {"text": "Read the test file"},
                },
                frozenset(),
            )
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            with store.condition:
                row = store.row("SELECT delivery FROM permission_requests WHERE state = 'pending'")
            if row:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("Child did not open a permission card")
        driver = drivers[0]
        print(json.dumps({"group": driver.process.pid, "delivery": row["delivery"]}), flush=True)
        if not sys.stdin.readline():
            return
        if scenario == "quit":
            return
        if scenario == "stop":
            assert runtime.call(lambda manager: manager.stop(session["id"]))
        elif scenario == "die":
            runtime.call(lambda manager: driver.process.write(b"die\n"))
        else:
            raise AssertionError(scenario)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with store.condition:
                row = store.row("SELECT state FROM deliveries WHERE session = ?", session["id"])
            if row["state"] in {"failed", "cancelled"}:
                return
            time.sleep(0.02)
        raise AssertionError("Child's turn did not settle")
    finally:
        service.stop()


if __name__ == "__main__":
    supervise(Path(sys.argv[1]), sys.argv[2])
