"""The ACP connector through its real process. The harness schema-checks every message."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from acp_fake import wire
from claude_settings import claude_settings
from process_harness import TOKEN, ConnectorProcess, ProtocolError, timestamp
from test_acp import requests

from macpd.agentops.credentials import TOKEN_ENV

_HERE = Path(__file__).resolve().parent
_FIXTURES = json.loads(
    (_HERE.parents[2] / "contracts" / "v3" / "process-fixtures.json").read_text()
)
# A fixture value with a credential's shape. The scripted child never uses it.
_CREDENTIAL = "agent-ops-fixture-credential-5f0c2a9e"


class Case:
    def __init__(self, root):
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.entry = root / "acp_fake.py"
        shutil.copyfile(_HERE / "acp_fake.py", self.entry)
        self.cli = root / "test-version"
        self.cli.write_text(f"#!{sys.executable}\nprint('2.1.400 (Claude Code)')\n")
        self.cli.chmod(0o700)
        self.scratch = root / "connector"
        self.scratch.mkdir(mode=0o700)
        self.processes = []

    def settings(self, **changes):
        return {**claude_settings(Path(sys.executable), self.entry, self.cli), **changes}

    def connector(self, settings=None, *, initialize=True):
        process = ConnectorProcess(
            self.settings() if settings is None else settings, self.scratch, initialize=initialize
        )
        self.processes.append(process)
        return process

    async def close(self):
        for process in self.processes:
            await process.shutdown()
        for process in self.processes:
            stderr = "\n".join(process.stderr_lines)
            assert TOKEN not in stderr
            assert _CREDENTIAL not in stderr

    def spec(self, **changes):
        return {
            "id": "ses_" + uuid4().hex,
            "name": "Test worker",
            "folder": str(self.project),
            "profile": "neutral",
            "permissions": "ask",
            "model": None,
            "brief": None,
            "conversation": "direct",
            **changes,
        }


def _agent_ops():
    return {
        "name": "macp",
        "command": sys.executable,
        "args": ["-c", "pass"],
        "env": {TOKEN_ENV: _CREDENTIAL},
    }


def _session(spec, native_id):
    return {
        "spec": spec,
        "kind": "managed",
        "nativeId": native_id,
        "state": "ready",
        "toolVersion": "2.1.400",
        "hasCompletedTurn": False,
    }


def _delivery(prompt):
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    return {"id": uuid4().hex, "frame": {}, "prompt": prompt, "expiresAt": timestamp(expires)}


def _events(process, delivery_id):
    return [
        params["event"]
        for kind, params in process.received
        if kind == "event" and params["event"]["deliveryId"] == delivery_id
    ]


def _ended(process, delivery_id):
    return any(event["kind"] == "ended" for event in _events(process, delivery_id))


@pytest.fixture
def case(tmp_path):
    case = Case(tmp_path)
    try:
        yield case
    finally:
        for process in case.processes:
            process.kill()


def run(case, scenario):
    async def main():
        try:
            await scenario()
        finally:
            await case.close()

    asyncio.run(main())


async def _open(process, spec):
    opened = await process.request("session/open", {"spec": spec, "agentOps": _agent_ops()})
    assert opened["state"] == "ready"
    return _session(spec, opened["nativeId"])


async def _deliver(process, session, prompt):
    delivery = _delivery(prompt)
    await process.request("session/deliver", {"session": session, "delivery": delivery})
    return delivery["id"]


def test_initialize_answers_and_errors(case):
    async def scenario():
        process = case.connector()
        await process.ensure_started()
        assert process.result["interfaces"] == ["session"]
        assert process.result["program"]["name"] == "macp-acp-connector"
        assert process.result["protocol"] == {"major": 1, "minor": 0}

        for fixture in _FIXTURES:
            if fixture["schema"] == "process/initialize-request" and fixture["valid"]:
                fresh = case.connector(initialize=False)
                await fresh.ensure_started()
                result = await fresh.send(fixture["value"])
                assert result["interfaces"] == ["session"]

        message = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        params = process.initialize_params()
        unsupported = case.connector(initialize=False)
        await unsupported.ensure_started()
        with pytest.raises(ProtocolError) as caught:
            await unsupported.send(
                {**message, "params": {**params, "protocol": {"major": 2, "minor": 0}}},
                check=False,
            )
        assert (caught.value.code, caught.value.message) == (-32602, "Unsupported protocol version")

        malformed = case.connector(initialize=False)
        await malformed.ensure_started()
        settings = {"id": "acp", "settings": {"command": "not-a-list"}}
        with pytest.raises(ProtocolError) as caught:
            await malformed.send({**message, "params": {**params, "connector": settings}})
        assert (caught.value.code, caught.value.message) == (
            -32602,
            "Invalid connector setting: command",
        )

        relative = case.connector(initialize=False)
        await relative.ensure_started()
        with pytest.raises(ProtocolError) as caught:
            await relative.send(
                {**message, "params": {**params, "programs": {"test-agent": "bin/test-agent"}}}
            )
        assert (caught.value.code, caught.value.message) == (
            -32602,
            "Invalid connector setting: programs",
        )

        with pytest.raises(ProtocolError) as caught:
            await process.request("initialize", params)
        assert caught.value.code == -32600

        early = case.connector(initialize=False)
        await early.ensure_started()
        with pytest.raises(ProtocolError) as caught:
            await early.request("session/check", {})
        assert (caught.value.code, caught.value.message) == (-32600, "Not initialized")

        with pytest.raises(ProtocolError) as caught:
            await process.request("provider/connector", {"session": case.spec()})
        assert (caught.value.code, caught.value.message) == (-32601, "Method not found")

    run(case, scenario)


def test_malformed_lines_get_parse_errors(case):
    async def scenario():
        process = case.connector()
        await process.ensure_started()
        for line in (b"{bad-json\n", b'{"jsonrpc": "2.0", "id": 1, "id": 2, "method": "x"}\n'):
            before = len(process.received)
            process.process.stdin.write(line)
            await process.process.stdin.drain()
            await process.wait(lambda: len(process.received) > before, "a parse error")
            assert process.received[-1] == ("response", None)
        # Reading continues after a malformed line.
        assert (await process.request("session/check"))["state"] == "ready"

    run(case, scenario)


def test_ping_is_answered_by_the_connector_alone(case):
    async def scenario():
        process = case.connector()
        sent_at = timestamp(datetime.now(timezone.utc))
        before = await process.request("ping", {"pingId": "ping-1-0a1b2c3d", "sentAt": sent_at})
        assert (before["pingId"], before["sentAt"]) == ("ping-1-0a1b2c3d", sent_at)
        assert before["answeredAt"].endswith("Z")
        session = await _open(process, case.spec())
        after = await process.request("ping", {"pingId": "ping-2-0a1b2c3d", "sentAt": sent_at})
        assert (after["pingId"], after["sentAt"]) == ("ping-2-0a1b2c3d", sent_at)
        missing = {
            "jsonrpc": "2.0",
            "id": process._next_id(),
            "method": "ping",
            "params": {"sentAt": sent_at},
        }
        with pytest.raises(ProtocolError) as caught:
            await process.send(missing, check=False)
        assert caught.value.code == -32602
        assert requests(case.project, "session/prompt") == []
        assert await process.request("session/close", {"session": session}) == {}

    run(case, scenario)


async def _liveness(process, session_id):
    answer = await process.request("capability/keepalive/check", {"sessionId": session_id})
    return answer["state"]


def test_keepalive_check_reads_only_the_connector_state(case):
    async def scenario():
        process = case.connector()
        session = await _open(process, case.spec())
        session_id = session["spec"]["id"]
        sent = requests(case.project)
        sent_at = timestamp(datetime.now(timezone.utc))
        for index in range(3):
            assert await _liveness(process, session_id) == "alive"
            await process.request("ping", {"pingId": f"ping-{index}-0a1b2c3d", "sentAt": sent_at})
        # The agent receives nothing for a check or a ping.
        assert requests(case.project) == sent
        assert requests(case.project, "session/prompt") == []
        assert await _liveness(process, case.spec()["id"]) == "gone"
        missing = {
            "jsonrpc": "2.0",
            "id": process._next_id(),
            "method": "capability/keepalive/check",
            "params": {},
        }
        with pytest.raises(ProtocolError) as caught:
            await process.send(missing, check=False)
        assert caught.value.code == -32602
        assert await process.request("session/close", {"session": session}) == {}
        assert await _liveness(process, session_id) == "gone"

    run(case, scenario)


def test_keepalive_check_sees_an_agent_that_exited(case):
    async def scenario():
        process = case.connector()
        session = await _open(process, case.spec())
        session_id = session["spec"]["id"]
        delivery_id = await _deliver(process, session, "exit")
        await process.wait(lambda: _ended(process, delivery_id), "the ended event")
        assert await _liveness(process, session_id) == "gone"

    run(case, scenario)


def test_check_open_deliver_close(case):
    async def scenario():
        process = case.connector()
        check = await process.request("session/check", {})
        assert (check["state"], check["toolVersion"], check["missing"]) == ("ready", "2.1.400", [])
        session = await _open(process, case.spec())
        delivery_id = await _deliver(process, session, "ready")
        deliver_request = process._serial
        await process.wait(lambda: _ended(process, delivery_id), "the ended event")
        response = process.received.index(("response", deliver_request))
        first = next(
            index
            for index, (kind, params) in enumerate(process.received)
            if kind == "event" and params["event"]["deliveryId"] == delivery_id
        )
        assert response < first
        events = _events(process, delivery_id)
        assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
        assert "".join(event["block"] for event in events if event["kind"] == "text") == "READY"
        ended = [event for event in events if event["kind"] == "ended"]
        assert [event["outcome"] for event in ended] == ["completed"]
        assert {params["sessionId"] for kind, params in process.received if kind == "event"} == {
            session["spec"]["id"]
        }
        assert await process.request("session/close", {"session": session}) == {}

    run(case, scenario)


def test_permission_round_trip(case):
    async def scenario():
        process = case.connector()
        session = await _open(process, case.spec())
        delivery_id = await _deliver(process, session, "permit")
        await process.wait(
            lambda: any(event["kind"] == "permission" for event in _events(process, delivery_id)),
            "the permission event",
        )
        (permission,) = [
            event for event in _events(process, delivery_id) if event["kind"] == "permission"
        ]
        settle = {
            "sessionId": session["spec"]["id"],
            "deliveryId": delivery_id,
            "permissionId": permission["id"],
            "decision": {"decision": "allow"},
        }
        assert await process.request("session/settle_permission", settle) == {}
        await process.wait(lambda: _ended(process, delivery_id), "the ended event")
        events = _events(process, delivery_id)
        assert events[-1]["outcome"] == "completed"
        assert "".join(event["block"] for event in events if event["kind"] == "text") == "AFTER"
        with pytest.raises(ProtocolError) as caught:
            await process.request("session/settle_permission", settle)
        assert (caught.value.code, caught.value.message) == (-32602, "Unknown permission request")

    run(case, scenario)


def test_interrupt_forwards_and_ends_interrupted(case):
    async def scenario():
        process = case.connector()
        session = await _open(process, case.spec())
        delivery_id = await _deliver(process, session, "held")
        await process.wait(
            lambda: any(event["kind"] == "text" for event in _events(process, delivery_id)),
            "partial text",
        )
        result = await process.request(
            "session/interrupt", {"session": session, "deliveryId": delivery_id}
        )
        assert result == {"forwarded": True}
        await process.wait(lambda: _ended(process, delivery_id), "the ended event")
        assert _events(process, delivery_id)[-1]["outcome"] == "interrupted"

    run(case, scenario)


def test_set_permissions_over_the_process(case):
    async def scenario():
        process = case.connector()
        session = await _open(process, case.spec())
        session_id = session["spec"]["id"]
        changed = {**session, "spec": {**session["spec"], "permissions": "allow-edits"}}
        params = {"session": changed, "permissions": "allow-edits"}
        assert await process.request("session/set_permissions", params) == {}
        listed = await process.request("capability/modes/list", {"sessionId": session_id})
        assert listed["current"] == "acceptEdits"
        invalid = {
            "jsonrpc": "2.0",
            "id": "invalid-level",
            "method": "session/set_permissions",
            "params": {"session": changed, "permissions": "Allow-edits"},
        }
        with pytest.raises(ProtocolError) as caught:
            await process.send(invalid, check=False)
        assert caught.value.code == -32602
        # The Claude Code pack maps bypass to a mode this agent does not list.
        with pytest.raises(ProtocolError) as caught:
            await process.request(
                "session/set_permissions", {"session": changed, "permissions": "bypass"}
            )
        assert (caught.value.code, caught.value.data["reason"]) == (-32000, "unsupported")
        listed = await process.request("capability/modes/list", {"sessionId": session_id})
        assert listed["current"] == "acceptEdits"

    run(case, scenario)


def test_session_failures(case):
    async def scenario():
        settings = case.settings()
        settings["requires"][1]["path"] = settings["command"][1] = str(case.root / "absent.js")
        missing = case.connector(settings)
        check = await missing.request("session/check", {})
        assert (check["state"], check["reason"], check["missing"]) == (
            "blocked",
            "not-installed",
            ["adapter"],
        )

        process = case.connector()
        with pytest.raises(ProtocolError) as caught:
            await process.request(
                "session/open",
                {"spec": case.spec(profile="personal"), "agentOps": _agent_ops()},
            )
        assert caught.value.code == -32000
        assert caught.value.data["reason"] == "unsupported"

    run(case, scenario)


def test_shutdown_reaps_the_acp_child(case):
    async def scenario():
        process = case.connector()
        session = await _open(process, case.spec())
        delivery_id = await _deliver(process, session, "ready")
        await process.wait(lambda: _ended(process, delivery_id), "the ended event")
        (pid,) = {row["pid"] for row in wire(case.project) if "launch" in row}
        assert await process.request("shutdown", {}) == {}
        assert await asyncio.wait_for(process.process.wait(), 30) == 0
        deadline = time.monotonic() + 10
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, "The ACP child outlived the connector"
            await asyncio.sleep(0.01)

    run(case, scenario)
