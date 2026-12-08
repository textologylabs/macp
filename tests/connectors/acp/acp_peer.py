"""Shared conformance controls for the real ACP driver and a local child."""

from __future__ import annotations

import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path

from claude_settings import claude_settings
from conformance.peers import FakeHost

from macp_connector_acp.driver import AcpDriver
from macp_connector_acp.settings import parse_settings
from macpd.api import session_routes
from macpd.sessions.host import ManagedHost

_ENTRY = Path(__file__).with_name("acp_child.py")


class ConformanceAcpHost(FakeHost):
    def __init__(self, root, clock):
        super().__init__(root, clock)
        self.binary = root / "fixture-claude"
        self.binary.write_text(
            '#!/bin/sh\n[ "$1" = "--version" ] || exit 77\nprintf "2.1.400 (Claude Code)\\n"\n'
        )
        self.binary.chmod(0o700)
        self.home = root / "home"
        self.home.mkdir()
        self.auth = "account"
        self.process_host = self._process_host()

    def _process_host(self):
        return ManagedHost(self.root / "scratch", self.agent_ops_server, self.credentials.revoke)

    def scratch(self, session_id):
        return self.process_host.scratch(session_id)

    async def launch(self, session_id, executable, args, *, cwd, env):
        self.launches.append((session_id, executable, tuple(args), cwd))
        scratch = self.scratch(session_id)
        for marker in scratch.glob("prompt-*"):
            marker.unlink()
        for name in ("loaded", "cancelled", "command.json"):
            (scratch / name).unlink(missing_ok=True)
        (scratch / ".acp-fake.json").write_text(json.dumps({"auth": self.auth}))
        return await self.process_host.launch(
            session_id,
            executable,
            args,
            cwd=cwd,
            env={**env, "HOME": str(self.home)},
        )

    async def reap(self, session_id):
        await self.process_host.reap_session(session_id)

    async def close(self):
        await self.process_host.close()

    async def restart(self):
        await self.close()
        self.process_host = self._process_host()


class ScriptedAcpPeer:
    kind = "managed"
    driver_version = "0.109.0"
    # AcpTurn accepts on substantive output or prompt completion, with no acceptance-only update.
    accepts_before_read = False
    # AcpTurn labels usage itself and projects tool status without raw tool input or output detail.
    usage_source = "claude-agent-acp"
    permission_activity_status = {"allow": "completed", "deny": "failed"}
    permission_activity_has_detail = False
    declares = session_routes._DECLARES
    host_type = ConformanceAcpHost

    def __init__(self, host, case):
        self.host = host
        self.case = case
        self.driver = AcpDriver(
            host, parse_settings(claude_settings(Path(sys.executable), _ENTRY, host.binary))
        )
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
