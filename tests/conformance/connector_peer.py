"""Shared conformance controls for sessions served by the fake connector program."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

from macpd.process import ProcessHost
from macpd.sessions.connector_client import ConnectorSessions
from macpd.sessions.host import ManagedHost

from .connectors import fake_setup
from .peers import FakeHost, ScriptedManagedPeer


def _camel(name):
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def _wire(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {_camel(key): _wire(item) for key, item in value.items()}
    return value


class ConformanceConnectorHost(FakeHost):
    """A FakeHost whose launches go through a real ManagedHost and process host."""

    limits = None
    scope = "provider"
    connector_args: tuple[str, ...] = ()

    def __init__(self, root, clock):
        super().__init__(root, clock)
        self.control = root / "control"
        self.control.mkdir()
        self._build()

    def _build(self):
        self.managed = ManagedHost(
            self.root / "scratch", self.agent_ops_server, self.credentials.revoke
        )
        self.processes = ProcessHost(
            self,
            fake_setup(
                self.control,
                scope=self.scope,
                limits=self.limits,
                connector_args=self.connector_args,
            ),
            release=self.release,
        )
        self.sessions = ConnectorSessions(self.processes, self)

    def scratch(self, session_id):
        return self.managed.scratch(session_id)

    async def launch(self, session_id, executable, args, *, cwd, env):
        self.launches.append((session_id, executable, tuple(args), cwd))
        return await self.managed.launch(session_id, executable, args, cwd=cwd, env=env)

    async def reap(self, session_id):
        self.reaps.append(session_id)
        await self.sessions.reap_session(session_id)

    async def release(self, session_id):
        self.credentials.revoke(session_id)
        await self.managed.reap_session(session_id)

    async def close(self):
        try:
            await self.processes.close()
        finally:
            await self.managed.close()

    async def restart(self):
        await self.close()
        self._build()


class ConnectorFakePeer(ScriptedManagedPeer):
    """Drive the fake connector's test methods on the program bound to each session."""

    host_type = ConformanceConnectorHost

    def __init__(self, host, case):
        self.host = host
        self.case = case
        self.driver = lambda spec, _provider: host.sessions.client(spec)
        self.context = {}

    def bind(self, manager):
        self.host.processes.on_lost(manager.connector_lost)

    def _program(self, delivery):
        session_id = self.case.ledger._delivery(delivery)["session"]
        program = self.host.processes.bound(session_id)
        assert program is not None, "The session has no connector program"
        return program

    async def _emit(self, delivery, kind, **fields):
        params = {"deliveryId": delivery, "kind": kind, "at": self.host.now().isoformat()}
        params.update(_wire(fields))
        await self._program(delivery).request("fake/emit", params)

    async def _turn(self, delivery, condition, description):
        program = self._program(delivery)

        async def poll():
            while True:
                state = await program.request("fake/state", {})
                turn = state["turns"].get(delivery)
                if turn is not None and condition(turn):
                    return turn
                await asyncio.sleep(0.005)

        try:
            return await asyncio.wait_for(poll(), 5)
        except asyncio.TimeoutError:
            raise AssertionError(f"Timed out waiting for {description}") from None

    def block(self, reason):
        check = {
            "state": "blocked",
            "toolVersion": None,
            "login": None,
            "missing": [],
            "reason": reason,
            "detail": None,
        }
        (self.host.control / "check.json").write_text(json.dumps(check))

    async def accept(self, delivery):
        await self._emit(delivery, "accepted")

    async def text(self, delivery, text):
        await self._emit(delivery, "text", block=text)

    async def finish(self, delivery, **fields):
        await self._emit(delivery, "ended", **{"outcome": "completed", **fields})

    async def settle_interrupt(self, delivery):
        await self._turn(delivery, lambda turn: turn["cancelled"], "the connector interrupt")
        await self.finish(delivery, outcome="interrupted")

    async def remember(self, delivery, token):
        turn = await self._turn(delivery, lambda turn: True, "the delivered turn")
        assert token in turn["prompt"]
        self.context[turn["nativeId"]] = token
        await self.reply(delivery, "I will remember it.")

    async def recall(self, delivery):
        turn = await self._turn(delivery, lambda turn: True, "the delivered turn")
        await self.reply(delivery, self.context.get(turn["nativeId"]) or "I do not remember.")

    async def request_permission(self, delivery, folder):
        await self._emit(
            delivery,
            "activity",
            id="fixture-tool",
            origin="external",
            tool_kind="command",
            title="Review action",
            detail={"cwd": str(folder)},
            status="started",
        )
        await self._emit(
            delivery,
            "permission",
            id="fixture-rpc",
            tool_call_id="fixture-tool",
            tool="Bash",
            summary="Run the review action",
            action="command",
            detail={"command": "echo checked", "cwd": str(folder)},
            expires_at=self.host.now() + timedelta(minutes=5),
        )

    async def continue_after_permission(self, delivery):
        turn = await self._turn(
            delivery, lambda turn: "fixture-rpc" in turn["settlements"], "the settlement"
        )
        settled = turn["settlements"]["fixture-rpc"]
        assert settled is not None
        native_status = "completed" if settled["decision"] == "allow" else "denied"
        await self._emit(
            delivery,
            "activity",
            id="fixture-tool",
            origin="external",
            status=native_status,
            detail={"result": native_status},
        )
        await self.text(delivery, "The action succeeded.")
        await self.finish(delivery)

    def recovered(self, session):
        marker = self.host.control / f"recovered-{session['id']}"
        return marker.exists() and marker.read_text() == session["native_id"]

    async def report_usage(self, delivery):
        await self._emit(
            delivery,
            "usage",
            figures=dict(
                input_tokens=4,
                output_tokens=2,
                cache_read_tokens=None,
                cache_write_tokens=None,
                context_tokens=None,
                cost_usd=None,
            ),
            source=self.usage_source,
            scope="turn",
        )

    async def close(self):
        await self.host.close()
