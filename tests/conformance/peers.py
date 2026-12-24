"""Scripted managed peer and a real Store/Ledger conformance harness."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from macpd.agentops.credentials import TOKEN_ENV, SessionCredentials
from macpd.agentops.handler import Handler
from macpd.ledger import Ledger
from macpd.sessions.drivers.fake import FakeAdapter
from macpd.sessions.manager import SessionManager
from macpd.store.kernel import Store
from macpd.store.workspace import bootstrap_workspace


class FakeClock:
    def __init__(self):
        # Store envelope timestamps come from its wall clock. Seed the service clock
        # once at that boundary; every subsequent change is an explicit test step.
        self.value = datetime.now(timezone.utc)

    def now(self):
        return self.value

    def advance(self, **duration):
        self.value += timedelta(**duration)
        return self.value


class FakeProcess:
    """An inert process identity used to observe host reaping and fencing."""

    def __init__(self, pid, started_at):
        self.pid = pid
        self.started_at = started_at
        self.terminated = False
        self.stdin = []

    async def write(self, data):
        if self.terminated:
            raise BrokenPipeError
        self.stdin.append(data)

    async def read_stdout(self, limit):
        return b""

    async def read_stderr(self, limit):
        return b""

    async def wait(self):
        if not self.terminated:
            raise AssertionError("The fake process has not exited")
        return -15

    async def terminate_group(self):
        self.terminated = True


class FakeHost:
    def __init__(self, root, clock):
        self.root = root
        self.clock = clock
        self.credentials = SessionCredentials()
        self.reaps = []
        self.launches = []
        self.logs = []
        self.groups = {}
        self._secrets = set()

    async def launch(self, session_id, executable, args, *, cwd, env):
        existing = self.groups.get(session_id)
        if existing is not None and not existing.terminated:
            raise AssertionError("A previous process group has not been reaped")
        assert executable.is_absolute()
        process = FakeProcess(len(self.launches) + 1, self.now())
        self.groups[session_id] = process
        self.launches.append((session_id, executable, tuple(args), cwd))
        return process

    async def reap(self, session_id):
        self.reaps.append(session_id)
        process = self.groups.pop(session_id, None)
        if process is not None:
            await process.terminate_group()
        self.credentials.revoke(session_id)

    def scratch(self, session_id):
        scratch = self.root / "scratch" / session_id
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch

    def now(self):
        return self.clock.now()

    def agent_ops_server(self, session_id):
        descriptor = self.credentials.descriptor(session_id, self.root / "agent-ops.sock")
        self._secrets.add(descriptor["env"][TOKEN_ENV])
        return descriptor

    def log(self, message, *, fields):
        line = f"{message} {fields!r}"
        for secret in self._secrets:
            line = line.replace(secret, "[REDACTED]")
        self.logs.append(line)


class ScriptedManagedPeer:
    """Native-side controls reused by the scenarios when a driver is swapped."""

    kind = "managed"
    driver_version = "fixture-1"
    # FakeDriver scripts acceptance independently, and this peer supplies usage and activity detail.
    accepts_before_read = True
    usage_source = "scripted-native"
    permission_activity_status = {"allow": "completed", "deny": "denied"}
    permission_activity_has_detail = True
    permission_activity_detail_result = True
    declares = {
        "deliver.wake": "idle",
        "turn.stop": True,
        "turn.events": ["text", "activity"],
        "permissions.routed": True,
        "guide.plan": True,
        "presence": "exact",
        "evidence": ["delivered", "read", "usage"],
    }

    host_type = FakeHost

    def __init__(self, host, case):
        self.host = host
        self.driver = FakeAdapter(host)
        self.context = {}

    def block(self, reason):
        self.driver.check_result.update(state="blocked", reason=reason)

    async def accept(self, delivery):
        self.driver.script(delivery, {"kind": "accepted"})
        await self.driver.step(delivery)

    async def text(self, delivery, text):
        await self.driver.emit(delivery, "text", block=text)

    async def finish(self, delivery, **fields):
        await self.driver.emit(delivery, "ended", **{"outcome": "completed", **fields})

    async def settle_interrupt(self, delivery):
        assert self.driver.turns[delivery].cancelled
        await self.finish(delivery, outcome="interrupted")

    async def reply(self, delivery, text):
        await self.accept(delivery)
        await self.text(delivery, text)
        await self.finish(delivery)

    async def remember(self, delivery, token):
        turn = self.driver.turns[delivery]
        assert token in turn.delivery["prompt"]
        self.context[turn.native_id] = token
        await self.reply(delivery, "I will remember it.")

    async def recall(self, delivery):
        turn = self.driver.turns[delivery]
        token = self.context.get(turn.native_id)
        await self.reply(delivery, token or "I do not remember.")

    async def request_permission(self, delivery, folder):
        await self.driver.emit(
            delivery,
            "activity",
            id="fixture-tool",
            origin="external",
            tool_kind="command",
            title="Review action",
            detail={"cwd": str(folder)},
            status="started",
        )
        await self.driver.permission(
            delivery,
            "fixture-rpc",
            tool_call_id="fixture-tool",
            tool="Bash",
            summary="Run the review action",
            action="command",
            detail={"command": "echo checked", "cwd": str(folder)},
            expires_at=self.host.now() + timedelta(minutes=5),
        )

    async def continue_after_permission(self, delivery):
        # The manager schedules the native continuation independently of the decision API.
        await asyncio.sleep(0)
        settled = self.driver.turns[delivery].permission_settlements["fixture-rpc"]
        assert settled is not None
        native_status = "completed" if settled["decision"] == "allow" else "denied"
        await self.driver.emit(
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
        return session["id"] in self.driver.recoveries

    async def report_usage(self, delivery):
        await self.driver.emit(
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


class ManagedCase:
    def __init__(self, root, peer_type=ScriptedManagedPeer):
        self.workspace = bootstrap_workspace(root / "workspace")
        self.folder = root / "project"
        self.folder.mkdir()
        self.store = Store(self.workspace, None)
        self.clock = FakeClock()
        self.host = peer_type.host_type(root, self.clock)
        self.peer_type = peer_type
        self.peer = peer_type(self.host, self)
        self.counter = 0
        self._bind_manager()

    def _bind_manager(self):
        self.driver = self.peer.driver
        self.ledger = Ledger(self.store, clock=lambda: self.clock.now().isoformat())
        self.owner = self.store.authenticate(self.workspace.human.token)
        self.manager = SessionManager(
            self.ledger, self.driver, clock=self.clock.now, reap=self.host.reap
        )
        bind = getattr(self.peer, "bind", None)
        if bind is not None:
            bind(self.manager)

    async def restart(self):
        self.store.database.close()
        if hasattr(self.host, "restart"):
            await self.host.restart()
        self.store = Store(self.workspace, None)
        self.peer = self.peer_type(self.host, self)
        self._bind_manager()
        await self.manager.recover()

    async def open(self, name="agent", permissions="ask"):
        endpoint = f"{name}-endpoint"
        conversation = f"{name}-direct"
        topic = f"{name}-topic"
        with self.store.condition:
            self.store.ensure_direct_endpoint(endpoint, conversation, topic, guided=True)
        return await self.manager.create(
            self.owner,
            endpoint=endpoint,
            conversation=conversation,
            name=name,
            folder=self.folder,
            connector="example-agent",
            permissions=permissions,
            driver_version=self.peer.driver_version,
            declared_capabilities=self.peer.declares,
        )

    def ask(self, session, text="Review alpha and beta."):
        self.counter += 1
        topic = self.store.row(
            "SELECT id FROM topics WHERE conversation = ?", session["conversation"]
        )["id"]
        committed_at = self.clock.now().isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with self.store.condition, patch("macpd.store.kernel.utc_now", return_value=committed_at):
            _, message = self.store.post(
                self.owner,
                {
                    "idempotencyKey": f"ask-{self.counter}",
                    "intent": "ask",
                    "mentions": [],
                    "destination": {
                        "kind": "direct",
                        "conversationId": session["conversation"],
                        "topicId": topic,
                    },
                    "body": {"text": text},
                },
                frozenset(),
            )
        return message

    def cancel_request(self, message):
        request = self.store.row(
            "SELECT id FROM request_details WHERE message = ?", message["messageId"]
        )
        with self.store.condition:
            return self.store.rooms.personal_action(
                self.owner, request["id"], {"action": "cancel", "idempotencyKey": "cancel"}
            )

    def delivery(self, message):
        return self.store.row(
            """SELECT d.* FROM deliveries AS d JOIN delivery_items AS i ON i.delivery = d.id
               WHERE i.message = ? ORDER BY d.attempt DESC LIMIT 1""",
            message["messageId"],
        )

    def session(self, opened):
        return self.ledger._session(opened["id"])

    def facts(self, delivery):
        return [
            row["fact"]
            for row in self.store.rows(
                "SELECT fact FROM delivery_facts WHERE delivery = ? ORDER BY rowid", delivery
            )
        ]

    def replies(self, message):
        return self.store.rows(
            "SELECT payload, parent FROM messages WHERE parent = ?", message["messageId"]
        )

    async def op(self, session, delivery, operation, payload, *, key="", via="manager"):
        return await Handler(self.store).apply(
            session["id"], delivery, operation, payload, key, via
        )


@contextmanager
def managed_case(tmp_path, peer_type=ScriptedManagedPeer):
    case = ManagedCase(tmp_path, peer_type)
    try:
        yield case
    finally:
        case.store.database.close()
