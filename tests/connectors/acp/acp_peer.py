"""Shared conformance controls for the ACP connector process and a local child."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
from collections import defaultdict
from pathlib import Path

from claude_settings import claude_settings
from conformance.peers import FakeHost
from process_harness import AcpConnectorAdapter, ConnectorProcess

from macpd.api import session_routes

_HERE = Path(__file__).resolve().parent
_MARKERS = ("loaded", "cancelled", "command.json")


class ConformanceAcpHost(FakeHost):
    """The test side of the boundary. The connector launches and reaps the ACP children."""

    def __init__(self, root, clock):
        super().__init__(root, clock)
        self.binary = root / "fixture-claude"
        self.binary.write_text(
            '#!/bin/sh\n[ "$1" = "--version" ] || exit 77\nprintf "2.1.400 (Claude Code)\\n"\n'
        )
        self.binary.chmod(0o700)
        # The connector, not this host, launches the children, so the fixture
        # settings sit next to per-case copies of the scripted child.
        for name in ("acp_child.py", "acp_fake.py"):
            shutil.copyfile(_HERE / name, root / name)
        self.entry = root / "acp_child.py"
        self.auth = "account"
        self.connector_root = root / "connector"
        self.connector_root.mkdir(mode=0o700)
        self.connector_root.chmod(0o700)
        self.settings = claude_settings(Path(sys.executable), self.entry, self.binary)
        self.processes = []
        self.process = self._connector()

    @property
    def launches(self):
        """The command line of every ACP child the connector started for this case."""
        log = self.root / "acp-child-launches.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [tuple(json.loads(line)) for line in lines]

    @launches.setter
    def launches(self, value):
        # FakeHost starts with an empty list. The children record the real launches.
        assert value == []

    @property
    def auth(self):
        return json.loads((self.root / ".acp-fake.json").read_text())["auth"]

    @auth.setter
    def auth(self, value):
        (self.root / ".acp-fake.json").write_text(json.dumps({"auth": value}))

    def _connector(self):
        process = ConnectorProcess(self.settings, self.connector_root)
        process.on_stderr = self.logs.append
        self.processes.append(process)
        return process

    def scratch(self, session_id):
        # The private folder ManagedHost keeps inside the connector's TMPDIR.
        digest = hashlib.sha256(session_id.encode()).hexdigest()
        return self.connector_root / "macp-acp-sessions" / digest

    async def close(self):
        await self.process.shutdown()

    async def restart(self):
        await self.close()
        sessions = self.connector_root / "macp-acp-sessions"
        for scratch in sessions.iterdir() if sessions.exists() else ():
            for marker in scratch.glob("prompt-*"):
                marker.unlink()
            for name in _MARKERS:
                (scratch / name).unlink(missing_ok=True)
        self.process = self._connector()
        await self.process.ensure_started()


class ScriptedAcpPeer:
    kind = "managed"
    driver_version = "0.109.0"
    # AcpTurn accepts on substantive output or prompt completion, with no acceptance-only update.
    accepts_before_read = False
    # AcpTurn labels usage itself and projects tool status without raw output. A command
    # tool's detail carries only its command, and the denial is the tool's status.
    usage_source = "claude-agent-acp"
    permission_activity_status = {"allow": "completed", "deny": "denied"}
    permission_activity_has_detail = True
    permission_activity_detail_result = False
    declares = session_routes._DECLARES
    host_type = ConformanceAcpHost

    def __init__(self, host, case):
        self.host = host
        self.case = case
        self.driver = AcpConnectorAdapter(host, host.process)
        self.prompt_counts = defaultdict(int)

    def block(self, reason):
        if reason == "not-installed":
            self.host.binary.chmod(0o600)
        else:
            assert reason == "sign-in-needed"
            self.host.binary.chmod(0o700)
            self.host.auth = "required"

    def _scratch(self, delivery):
        return self.host.scratch(self.case.ledger._delivery(delivery)["session"])

    @staticmethod
    async def _wait(condition, description):
        async def poll():
            while not condition():
                await asyncio.sleep(0.005)

        try:
            await asyncio.wait_for(poll(), 5)
        except asyncio.TimeoutError:
            raise AssertionError(f"Timed out waiting for {description}") from None

    async def _command(self, delivery, command, value=None):
        control = self._scratch(delivery) / "command.json"
        assert not control.exists()
        temporary = control.with_suffix(".pending")
        temporary.write_text(json.dumps([command, value]))
        temporary.replace(control)
        await self._wait(lambda: not control.exists(), f"ACP child to handle {command}")

    def _events(self, delivery, kind):
        return self.case.store.rows(
            "SELECT seq FROM native_turn_events WHERE delivery = ? AND kind = ?",
            delivery,
            kind,
        )

    async def accept(self, delivery):
        scratch = self._scratch(delivery)
        self.prompt_counts[scratch] += 1
        marker = scratch / f"prompt-{self.prompt_counts[scratch]}"
        await self._wait(marker.exists, "ACP child to receive session/prompt")
        # ACP has no standalone prompt acceptance notification. The production
        # driver records acceptance on qualifying output or a prompt response.

    async def text(self, delivery, text):
        count = len(self._events(delivery, "text"))
        await self._command(delivery, "text", text)
        await self._wait(lambda: len(self._events(delivery, "text")) > count, "projected ACP text")

    async def finish(self, delivery):
        await self._command(delivery, "finish", "end_turn")
        await self._finished(delivery)

    async def _finished(self, delivery):
        await self._wait(lambda: self._events(delivery, "ended"), "ACP prompt response")

    async def settle_interrupt(self, delivery):
        cancelled = self._scratch(delivery) / "cancelled"
        await self._wait(cancelled.exists, "ACP child to receive session/cancel")
        await self._command(delivery, "finish", "cancelled")
        await self._finished(delivery)

    async def reply(self, delivery, text):
        await self.accept(delivery)
        await self.text(delivery, text)
        await self.finish(delivery)

    async def remember(self, delivery, token):
        await self.accept(delivery)
        await self._command(delivery, "remember", token)
        await self._finished(delivery)

    async def recall(self, delivery):
        await self.accept(delivery)
        await self._command(delivery, "recall")
        await self._finished(delivery)

    async def request_permission(self, delivery, folder):
        assert folder == self.case.folder
        await self._command(delivery, "permission")
        await self._wait(lambda: self._events(delivery, "permission"), "ACP permission request")

    async def continue_after_permission(self, delivery):
        await self._finished(delivery)

    def recovered(self, session):
        marker = self.host.scratch(session["id"]) / "loaded"
        return marker.exists() and marker.read_text() == session["native_id"]

    async def report_usage(self, delivery):
        await self._command(delivery, "usage")

    async def close(self):
        try:
            for row in self.case.store.rows("SELECT * FROM sessions WHERE native_id IS NOT NULL"):
                await self.driver.close(self.case.manager._session(row))
        finally:
            await self.host.close()
