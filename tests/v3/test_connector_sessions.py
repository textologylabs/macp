"""The session manager with sessions served by connector programs through the host."""

from __future__ import annotations

import asyncio
import json
from functools import wraps

import pytest
from conformance.connector_peer import ConformanceConnectorHost, ConnectorFakePeer
from conformance.connectors import fake_program
from conformance.peers import managed_case

from macpd.api import session_routes
from macpd.process import ProcessLimits, ProgramError
from macpd.sessions.manager import RESTART_BACKOFF


class QuickHost(ConformanceConnectorHost):
    limits = ProcessLimits(request_timeout=0.5, shutdown_timeout=1.0, restart_backoff=0.3)


class QuickPeer(ConnectorFakePeer):
    host_type = QuickHost


class SlowStartHost(ConformanceConnectorHost):
    limits = ProcessLimits(
        request_timeout=0.5, initialize_timeout=1.5, shutdown_timeout=1.0, restart_backoff=0.3
    )


class SlowStartPeer(ConnectorFakePeer):
    host_type = SlowStartHost


class PingHost(ConformanceConnectorHost):
    limits = ProcessLimits(
        request_timeout=0.5,
        shutdown_timeout=1.0,
        restart_backoff=0.3,
        ping_interval=0.05,
        ping_timeout=0.1,
        ping_misses=2,
    )


class PingPeer(ConnectorFakePeer):
    host_type = PingHost


class KeepaliveHost(QuickHost):
    connector_args = ("--capabilities", "keepalive=1.0")


class KeepalivePeer(ConnectorFakePeer):
    host_type = KeepaliveHost


class SessionScopeHost(QuickHost):
    """One program per session, whose launches can be held back."""

    scope = "session"
    launch_delay = 0.0

    async def launch(self, session_id, executable, args, *, cwd, env):
        await asyncio.sleep(self.launch_delay)
        return await super().launch(session_id, executable, args, cwd=cwd, env=env)


class SessionScopePeer(ConnectorFakePeer):
    host_type = SessionScopeHost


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


async def _restarted(case):
    """Wait for the restarts that pulse started in the background, then hand out work."""
    await asyncio.gather(*list(case.manager._restarts.values()))
    await case.manager.pump()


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
        await _restarted(case)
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
async def test_missed_pongs_block_the_session_and_a_request_restarts_it(tmp_path):
    with managed_case(tmp_path, PingPeer) as case:
        try:
            session = await case.open()
            lost = case.host.processes.bound(session["id"])
            assert lost is not None
            await lost.request("fake/configure", {"hang": ["ping"]})
            await _wait(lambda: case.session(session)["state"] == "blocked", "the session to block")
            assert case.session(session)["reason"] == "timeout"
            assert _presence(case, session) == "away"
            assert not lost.available
            message = case.ask(session)
            await case.manager.pump()
            held = case.delivery(message)
            assert (held["state"], held["held_reason"]) == ("held", "blocked")
            await case.manager.pulse()
            await _restarted(case)
            program = case.host.processes.bound(session["id"])
            assert program is not None and program.pid != lost.pid
            assert case.peer.recovered(session)
            assert case.session(session)["state"] == "ready"
            assert _presence(case, session) != "away"
            await case.peer.reply(case.delivery(message)["id"], "Still here.")
            assert _reply(case, message) == "Still here."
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
        await _restarted(case)
        assert len(_launches(case)) == 2
        assert case.session(session)["state"] == "blocked"
        await asyncio.sleep(0.35)
        await case.manager.pulse()
        assert case.manager._restarts == {}
        assert len(_launches(case)) == 2
        assert case.session(session)["state"] == "blocked"
        assert case.delivery(message)["state"] == "held"
        assert case.manager._lost == {session["id"]}

        # After the backoff the next pulse starts the program again.
        connectors["fake"] = working
        case.clock.advance(seconds=RESTART_BACKOFF.total_seconds())
        await case.manager.pulse()
        await _restarted(case)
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


@asynchronous
async def test_a_hanging_restart_does_not_hold_up_the_tick(tmp_path):
    with managed_case(tmp_path, SlowStartPeer) as case:
        try:
            session = await case.open()
            await _crash(case, session)
            case.host.processes.setup.connectors["fake"] = fake_program("--hang-initialize")
            message = case.ask(session)
            await case.manager.pump()
            assert case.delivery(message)["held_reason"] == "blocked"

            loop = asyncio.get_running_loop()
            for _ in range(3):
                started = loop.time()
                await case.manager.pulse()
                assert loop.time() - started < 0.5
                await asyncio.sleep(0.05)
            # One restart at a time per session, still waiting on the handshake.
            assert len(_launches(case)) == 2
            assert set(case.manager._restarts) == {session["id"]}

            await _restarted(case)
            assert case.session(session)["state"] == "blocked"
            assert case.delivery(message)["state"] == "held"
            # The failed attempt backs off, past the process host's own backoff.
            await asyncio.sleep(0.35)
            await case.manager.pulse()
            assert case.manager._restarts == {}
            assert len(_launches(case)) == 2
        finally:
            await case.peer.close()


@asynchronous
async def test_removing_a_session_mid_restart_leaves_no_program_or_credential(tmp_path):
    with managed_case(tmp_path, SessionScopePeer) as case:
        try:
            session = await case.open()
            session_id = session["id"]
            await _crash(case, session)
            message = case.ask(session)
            await case.manager.pump()
            assert case.delivery(message)["held_reason"] == "blocked"

            case.host.launch_delay = 0.3
            await case.manager.pulse()
            restart = case.manager._restarts[session_id]
            await asyncio.sleep(0.05)
            assert not restart.done()

            await session_routes.action(
                case.manager, lambda: case.owner, session_id, {"action": "remove"}
            )
            assert restart.done()
            assert case.manager._restarts == {}
            await asyncio.sleep(0.4)
            await case.manager.pulse()
            assert case.session(session)["state"] == "stopped"
            assert case.delivery(message)["state"] == "cancelled"
            assert case.host.processes.bound(session_id) is None
            assert f"session:{session_id}" not in case.host.processes.programs
            assert session_id not in case.host.credentials._by_session
            assert case.manager._lost == set()
            assert [launch[0] for launch in case.host.launches] == [f"session:{session_id}"]
        finally:
            await case.peer.close()


# Keepalive


def _keepalive(case, on_idle="away"):
    case.manager._keepalive = lambda _provider: {"intervalSeconds": 60, "onIdle": on_idle}


async def _checked(case):
    """Pulse, then wait for the keepalive checks that pulse started."""
    await case.manager.pulse()
    await asyncio.gather(*list(case.manager._alive_checks.values()))


async def _fake_state(case, session):
    program = case.host.processes.bound(session["id"])
    assert program is not None
    return await program.request("fake/state", {})


@asynchronous
async def test_a_live_session_is_checked_once_per_interval_without_a_turn(tmp_path):
    with managed_case(tmp_path, KeepalivePeer) as case:
        try:
            _keepalive(case)
            session = await case.open()
            # The first pulse only records the session; a pulse inside the interval sends none.
            await _checked(case)
            case.clock.advance(seconds=30)
            await _checked(case)
            assert (await _fake_state(case, session))["keepaliveChecks"] == []
            case.clock.advance(seconds=31)
            await _checked(case)
            await _checked(case)
            state = await _fake_state(case, session)
            assert state["keepaliveChecks"] == [{"sessionId": session["id"]}]
            assert state["deliveries"] == []
            assert case.session(session)["state"] == "ready"
            assert _presence(case, session) != "away"
        finally:
            await case.peer.close()


@asynchronous
async def test_a_gone_session_shows_away_and_reloads_when_a_message_arrives(tmp_path):
    with managed_case(tmp_path, KeepalivePeer) as case:
        try:
            _keepalive(case, "away")
            session = await case.open()
            program = case.host.processes.bound(session["id"])
            await program.request("fake/configure", {"liveness": "gone"})
            await _checked(case)
            case.clock.advance(seconds=61)
            await _checked(case)
            blocked = case.session(session)
            assert (blocked["state"], blocked["reason"]) == ("blocked", "not-listening")
            assert _presence(case, session) == "away"
            # Without a message nothing reloads it.
            await case.manager.pulse()
            await _restarted(case)
            await case.manager.pulse()
            await _restarted(case)
            assert not case.peer.recovered(session)
            assert case.session(session)["state"] == "blocked"
            message = case.ask(session)
            await case.manager.pump()
            held = case.delivery(message)
            assert (held["state"], held["held_reason"]) == ("held", "blocked")
            await program.request("fake/configure", {"liveness": "alive"})
            await case.manager.pulse()
            await _restarted(case)
            assert case.peer.recovered(session)
            assert case.session(session)["state"] == "ready"
            assert _presence(case, session) != "away"
            assert case.host.processes.bound(session["id"]) is program
            await case.peer.reply(case.delivery(message)["id"], "Back again.")
            assert _reply(case, message) == "Back again."
            assert case.manager._lost == set()
        finally:
            await case.peer.close()


@asynchronous
async def test_a_gone_session_with_reload_recovers_at_once(tmp_path):
    with managed_case(tmp_path, KeepalivePeer) as case:
        try:
            _keepalive(case, "reload")
            session = await case.open()
            program = case.host.processes.bound(session["id"])
            await program.request("fake/configure", {"liveness": "gone"})
            await _checked(case)
            case.clock.advance(seconds=61)
            await _checked(case)
            blocked = case.session(session)
            assert (blocked["state"], blocked["reason"]) == ("blocked", "not-listening")
            assert case.manager._reload == {session["id"]}
            await case.manager.pulse()
            await _restarted(case)
            assert case.peer.recovered(session)
            assert case.session(session)["state"] == "ready"
            assert case.manager._reload == set()
            assert (await _fake_state(case, session))["deliveries"] == []
        finally:
            await case.peer.close()


@asynchronous
async def test_a_connector_without_keepalive_is_not_checked(case):
    try:
        _keepalive(case)
        session = await case.open()
        await _checked(case)
        case.clock.advance(seconds=61)
        await _checked(case)
        assert case.manager._alive_checks == {}
        assert (await _fake_state(case, session))["keepaliveChecks"] == []
        assert case.session(session)["state"] == "ready"
    finally:
        await case.peer.close()


@asynchronous
async def test_no_check_is_sent_during_a_turn(tmp_path):
    with managed_case(tmp_path, KeepalivePeer) as case:
        try:
            _keepalive(case)
            session = await case.open()
            await _checked(case)
            message = case.ask(session)
            await case.manager.pump()
            delivery = case.delivery(message)["id"]
            case.clock.advance(seconds=61)
            await _checked(case)
            assert (await _fake_state(case, session))["keepaliveChecks"] == []
            await case.peer.reply(delivery, "Done.")
            assert _reply(case, message) == "Done."
        finally:
            await case.peer.close()
