"""The Modes capability: listing, the current mode and ACP session/set_mode."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager

import pytest
from acp_fake import NATIVE_ID, configure
from process_harness import AcpConnectorAdapter, ProtocolError
from test_acp import Events, RecordingHost, opened, prompt, requests, run
from test_acp import fixture as fixture
from test_server import _open
from test_server import case as case
from test_server import run as run_process

from macp_connector_acp.driver import AcpDriver, Mode
from macp_connector_acp.settings import parse_settings
from macpd.sessions.adapter import AdapterError

_LISTED = (
    Mode("default", "default", None),
    Mode("acceptEdits", "acceptEdits", None),
    Mode("plan", "plan", None),
)


@asynccontextmanager
async def generic(fixture, **extra):
    """A driver with command-only settings, so no initial mode is enforced."""
    host = RecordingHost(fixture.root / "scratch", fixture.binary)
    settings = {"command": [sys.executable, str(fixture.entry)], **extra}
    try:
        yield AcpDriver(host, parse_settings(settings)), host
    finally:
        await host.close()


async def failure(call):
    with pytest.raises(AdapterError) as caught:
        await call
    return caught.value.code


def test_list_and_set_mode(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec())
            assert await driver.modes("first") == (_LISTED, "default")
            assert await driver.set_mode("first", "plan") == "plan"
            (request,) = requests(fixture.workspace, "session/set_mode")
            assert request["params"] == {"sessionId": NATIVE_ID, "modeId": "plan"}
            assert await driver.modes("first") == (_LISTED, "plan")
            events = await prompt(driver, host, session, "ready")
            assert (await events.next("ended"))["outcome"] == "completed"
            assert events.text() == ["READY"]

    run(exercise)


def test_unlisted_mode_is_unsupported_and_sends_nothing(fixture):
    async def exercise():
        async with fixture.run() as (driver, _host):
            await opened(driver, fixture.spec())
            assert await failure(driver.set_mode("first", "missing")) == "unsupported"
            assert requests(fixture.workspace, "session/set_mode") == []
            assert await driver.modes("first") == (_LISTED, "default")

    run(exercise)


def test_selectable_modes_restrict_the_owner_choice(fixture):
    async def exercise():
        async with generic(fixture, selectableModes=["default", "plan"]) as (driver, _host):
            await opened(driver, fixture.spec())
            assert await failure(driver.set_mode("first", "acceptEdits")) == "unsupported"
            assert requests(fixture.workspace, "session/set_mode") == []
            assert await driver.set_mode("first", "plan") == "plan"
            assert await driver.modes("first") == (_LISTED, "plan")

    run(exercise)


def test_agent_reporting_another_mode_after_set_is_stream_invalid(fixture):
    configure(fixture.workspace, forced_mode="acceptEdits")

    async def exercise():
        async with fixture.run() as (driver, _host):
            await opened(driver, fixture.spec())
            assert await failure(driver.set_mode("first", "plan")) == "stream-invalid"

    run(exercise)


def test_recover_returns_to_the_initial_mode(fixture):
    async def exercise():
        async with fixture.run() as (driver, host):
            session = await opened(driver, fixture.spec(), completed=True)
            assert await driver.set_mode("first", "plan") == "plan"
            await driver.recover(session, [], Events())
            assert await driver.modes("first") == (_LISTED, "default")
            events = await prompt(driver, host, session, "ready")
            assert (await events.next("ended"))["outcome"] == "completed"

    run(exercise)


def test_generic_settings_accept_agent_initiated_mode_changes(fixture):
    async def exercise():
        async with generic(fixture) as (driver, host):
            session = await opened(driver, fixture.spec())
            events = await prompt(driver, host, session, "switch-mode")
            assert (await events.next("ended"))["outcome"] == "completed"
            assert events.text() == ["READY"]
            assert await driver.modes("first") == (_LISTED, "plan")

    run(exercise)


def test_agent_without_modes(fixture):
    configure(fixture.workspace, no_modes=True)

    async def exercise():
        async with generic(fixture) as (driver, _host):
            await opened(driver, fixture.spec())
            assert await driver.modes("first") == ((), None)
            assert await failure(driver.set_mode("first", "default")) == "unsupported"
            assert requests(fixture.workspace, "session/set_mode") == []

    run(exercise)


def test_unknown_session_is_native_missing(fixture):
    async def exercise():
        async with fixture.run() as (driver, _host):
            assert await failure(driver.modes("absent")) == "native-missing"
            assert await failure(driver.set_mode("absent", "plan")) == "native-missing"

    run(exercise)


def test_modes_over_the_process(case):
    async def scenario():
        process = case.connector()
        await process.ensure_started()
        assert process.result["capabilities"] == {"modes": {"major": 1, "minor": 0}}
        session = await _open(process, case.spec())
        session_id = session["spec"]["id"]
        listed = await process.request("capability/modes/list", {"sessionId": session_id})
        assert listed == {
            "modes": [{"id": name, "name": name} for name in ("default", "acceptEdits", "plan")],
            "current": "default",
        }
        adapter = AcpConnectorAdapter(None, process)
        assert await adapter.set_mode(session, "plan") == "plan"
        modes, current = await adapter.modes(session)
        assert (len(modes), current) == (3, "plan")
        assert await failure(adapter.set_mode(session, "missing")) == "unsupported"
        absent = case.spec()["id"]
        for method, params in (
            ("capability/modes/list", {"sessionId": absent}),
            ("capability/modes/set", {"sessionId": absent, "modeId": "plan"}),
        ):
            with pytest.raises(ProtocolError) as caught:
                await process.request(method, params)
            assert caught.value.code == -32000
            assert caught.value.data["reason"] == "native-missing"

    run_process(case, scenario)
