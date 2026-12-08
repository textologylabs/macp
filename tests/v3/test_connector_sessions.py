"""The session manager with sessions served by connector programs through the host."""

from __future__ import annotations

import asyncio
import json
from functools import wraps

import pytest
from conformance.connector_peer import ConformanceConnectorHost, ConnectorFakePeer
from conformance.connectors import fake_program
from conformance.peers import managed_case

from macpd.process import ProcessLimits, ProgramError


class QuickHost(ConformanceConnectorHost):
    limits = ProcessLimits(request_timeout=0.5, shutdown_timeout=1.0, restart_backoff=0.3)


class QuickPeer(ConnectorFakePeer):
    host_type = QuickHost


def asynchronous(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


async def _wait(condition, description, timeout=5):
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(poll(), timeout)
    except asyncio.TimeoutError:
        raise AssertionError(f"Timed out waiting for {description}") from None


def _reply(case, message):
    (reply,) = case.replies(message)
    return json.loads(reply["payload"])["body"]["text"]


async def _crash(case, session):
    program = case.host.processes.bound(session["id"])
    assert program is not None
    with pytest.raises(ProgramError):
        await program.request("fake/misbehave", {"action": "crash"})
    await _wait(lambda: case.session(session)["state"] == "blocked", "the session to block")
    return program


def _presence(case, session):
    with case.store.condition:
        return case.store.identity.describe(session["endpoint"])["presence"]


def _launches(case):
    return [launch for launch in case.host.launches if launch[0].startswith("connector:")]


@pytest.fixture
def case(tmp_path):
    with managed_case(tmp_path, QuickPeer) as case:
        yield case


@asynchronous
async def test_crash_blocks_the_session_and_a_request_restarts_it(case):
    try:
        session = await case.open()
        first = case.ask(session, "Review alpha.")
        await case.manager.pump()
        delivery = case.delivery(first)["id"]
        await case.peer.accept(delivery)
        await case.peer.text(delivery, "Half way.")
        lost = await _crash(case, session)

        row = case.delivery(first)
        assert (row["state"], row["failure"]) == ("failed", "stream-invalid")
        blocked = case.session(session)
        assert (blocked["state"], blocked["reason"]) == ("blocked", "stream-invalid")
        assert _presence(case, session) == "away"
        assert not case.replies(first)

        second = case.ask(session, "Review beta.")
        await case.manager.pump()
        held = case.delivery(second)
        assert (held["state"], held["held_reason"]) == ("held", "blocked")
        assert len(_launches(case)) == 1

        await case.manager.pulse()
        program = case.host.processes.bound(session["id"])
        assert program is not None and program.pid != lost.pid
        assert len(_launches(case)) == 2
        assert case.peer.recovered(session)
        assert case.session(session)["state"] == "ready"
        assert _presence(case, session) != "away"
        assert case.delivery(second)["state"] == "queued"
        await case.peer.reply(case.delivery(second)["id"], "Beta reviewed.")
        assert case.delivery(second)["state"] == "answered"
        assert _reply(case, second) == "Beta reviewed."
        assert case.manager._lost == set()
    finally:
        await case.peer.close()


@asynchronous
async def test_request_timeout_blocks_with_reason_timeout(case):
    try:
        session = await case.open()
        program = case.host.processes.bound(session["id"])
        await program.request("fake/configure", {"hang": ["session/deliver"]})
        message = case.ask(session)
        await case.manager.pump()
        row = case.delivery(message)
        assert (row["state"], row["failure"]) == ("failed", "timeout")
        await _wait(lambda: case.session(session)["state"] == "blocked", "the session to block")
        assert case.session(session)["reason"] == "timeout"
        assert _presence(case, session) == "away"
        assert not program.available
    finally:
        await case.peer.close()


@asynchronous
async def test_failed_restart_stays_blocked_without_respawn_inside_the_backoff(case):
    try:
        session = await case.open()
        await _crash(case, session)
        connectors = case.host.processes.setup.connectors
        working = connectors["fake"]
        connectors["fake"] = fake_program("--exit-initialize")
        message = case.ask(session)
        await case.manager.pump()
        assert case.delivery(message)["held_reason"] == "blocked"

        await case.manager.pulse()
        assert len(_launches(case)) == 2
        assert case.session(session)["state"] == "blocked"
        await case.manager.pulse()
        assert len(_launches(case)) == 2
        assert case.session(session)["state"] == "blocked"
        assert case.delivery(message)["state"] == "held"
        assert case.manager._lost == {session["id"]}

        # After the backoff the next pulse starts the program again.
        connectors["fake"] = working
        await asyncio.sleep(0.35)
        await case.manager.pulse()
        assert len(_launches(case)) == 3
        assert case.session(session)["state"] == "ready"
        await case.peer.reply(case.delivery(message)["id"], "Recovered.")
        assert _reply(case, message) == "Recovered."
    finally:
        await case.peer.close()


@asynchronous
async def test_idle_lost_session_is_not_restarted_without_a_request(case):
    try:
        session = await case.open()
        await _crash(case, session)
        await case.manager.pulse()
        await case.manager.pulse()
        assert len(_launches(case)) == 1
        assert case.session(session)["state"] == "blocked"
        assert case.manager._lost == {session["id"]}
    finally:
        await case.peer.close()
