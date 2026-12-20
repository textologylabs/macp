"""The Modes capability: listing, the current mode and ACP session/set_mode."""

from __future__ import annotations

import asyncio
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
        assert process.result["capabilities"] == {
            "modes": {"major": 1, "minor": 0},
            "keepalive": {"major": 1, "minor": 0},
        }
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


_LEVELS = {
    "configOptions": [{"configId": "mode", "value": "default"}],
    "initialMode": "default",
    "permissionLevels": {"ask": {"mode": "default"}, "allow-edits": {"mode": "acceptEdits"}},
}


def _at(fixture, level, identifier="first"):
    return {**fixture.spec(identifier), "permissions": level}


def _mode_options(request):
    return [item for item in request["params"]["configOptions"] if item["configId"] == "mode"]


def test_a_mapped_level_opens_in_its_mode(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, _host):
            await opened(driver, _at(fixture, "allow-edits"))
            (request,) = requests(fixture.workspace, "session/new")
            assert _mode_options(request) == [{"configId": "mode", "value": "acceptEdits"}]
            assert await driver.modes("first") == (_LISTED, "acceptEdits")
            assert requests(fixture.workspace, "session/set_mode") == []

    run(exercise)


def test_a_mapped_level_without_a_pinned_mode_adds_one(fixture):
    async def exercise():
        levels = {"permissionLevels": {"plan-only": {"mode": "plan"}}}
        async with generic(fixture, **levels) as (driver, _host):
            await opened(driver, _at(fixture, "plan-only"))
            (request,) = requests(fixture.workspace, "session/new")
            assert _mode_options(request) == [{"configId": "mode", "value": "plan"}]
            assert await driver.modes("first") == (_LISTED, "plan")

    run(exercise)


def test_an_unmapped_level_keeps_the_initial_mode(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, _host):
            await opened(driver, _at(fixture, "trust-all"))
            (request,) = requests(fixture.workspace, "session/new")
            assert _mode_options(request) == [{"configId": "mode", "value": "default"}]
            assert await driver.modes("first") == (_LISTED, "default")

    run(exercise)


def test_an_agent_that_ignores_the_level_mode_fails_the_open(fixture):
    configure(fixture.workspace, ignore_mode_request=True)

    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, _host):
            assert await failure(driver.open(_at(fixture, "allow-edits"))) == "unsupported"

    run(exercise)


def test_modes_refuse_a_mode_a_level_owns(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, _host):
            await opened(driver, _at(fixture, "allow-edits"))
            for mode in ("default", "acceptEdits"):
                assert await failure(driver.set_mode("first", mode)) == "unsupported"
            assert requests(fixture.workspace, "session/set_mode") == []
            assert await driver.modes("first") == (_LISTED, "acceptEdits")

    run(exercise)


def test_deliver_returns_a_drifted_session_to_its_level_mode(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, host):
            session = await opened(driver, _at(fixture, "allow-edits"))
            assert await driver.set_mode("first", "plan") == "plan"
            events = await prompt(driver, host, session, "ready")
            assert (await events.next("ended"))["outcome"] == "completed"
            assert [
                item["params"]["modeId"] for item in requests(fixture.workspace, "session/set_mode")
            ] == [
                "plan",
                "acceptEdits",
            ]
            assert await driver.modes("first") == (_LISTED, "acceptEdits")

    run(exercise)


def test_recover_returns_to_the_level_mode(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, _host):
            session = await opened(driver, _at(fixture, "allow-edits"), completed=True)
            assert await driver.set_mode("first", "plan") == "plan"
            await driver.recover(session, [], Events())
            (request,) = requests(fixture.workspace, "session/load")
            assert _mode_options(request) == [{"configId": "mode", "value": "acceptEdits"}]
            assert await driver.modes("first") == (_LISTED, "acceptEdits")

    run(exercise)


def _changed(session, level):
    return {**session, "spec": {**session["spec"], "permissions": level}}


def test_set_permissions_switches_a_turn_to_the_level_mode(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, host):
            session = await opened(driver, _at(fixture, "ask"))
            events = await prompt(driver, host, session, "held")
            await driver.set_permissions(_changed(session, "allow-edits"), "allow-edits")
            assert await driver.modes("first") == (_LISTED, "acceptEdits")
            await driver.set_permissions(_changed(session, "allow-edits"), "allow-edits")
            # An unmapped level runs in the initial mode.
            await driver.set_permissions(_changed(session, "trust-all"), "trust-all")
            assert [
                item["params"]["modeId"] for item in requests(fixture.workspace, "session/set_mode")
            ] == ["acceptEdits", "default"]
            assert await driver.interrupt(session, "delivery") is True
            assert (await events.next("ended"))["outcome"] == "interrupted"

    run(exercise)


def test_set_permissions_behind_a_pending_switch_waits_for_it(fixture):
    async def exercise():
        async with generic(fixture, **_LEVELS) as (driver, _host):
            session = await opened(driver, _at(fixture, "ask"))
            connection = driver._sessions["first"]
            change = asyncio.create_task(
                driver.set_permissions(_changed(session, "allow-edits"), "allow-edits")
            )
            while connection.pending_mode is None:
                await asyncio.sleep(0)
            # A restore sent while the first switch is still pending is not a no-op.
            await driver.set_permissions(_changed(session, "ask"), "ask")
            await change
            assert [
                item["params"]["modeId"] for item in requests(fixture.workspace, "session/set_mode")
            ] == ["acceptEdits", "default"]
            assert await driver.modes("first") == (_LISTED, "default")

    run(exercise)


def test_set_permissions_without_a_native_mode_sends_nothing(fixture):
    async def exercise():
        async with generic(fixture) as (driver, _host):
            session = await opened(driver, fixture.spec())
            await driver.set_permissions(_changed(session, "trust-all"), "trust-all")
            await driver.set_permissions(_changed(session, "ask"), "ask")
        async with generic(fixture, **_LEVELS) as (driver, _host):
            # No live connection: the next open or delivery applies the level.
            await driver.set_permissions(_changed(session, "allow-edits"), "allow-edits")
        assert requests(fixture.workspace, "session/set_mode") == []

    run(exercise)


def test_set_permissions_to_a_mode_the_agent_lacks_is_unsupported(fixture):
    async def exercise():
        levels = {**_LEVELS, "permissionLevels": {"bypass": {"mode": "bypassPermissions"}}}
        async with generic(fixture, **levels) as (driver, _host):
            session = await opened(driver, fixture.spec())
            change = driver.set_permissions(_changed(session, "bypass"), "bypass")
            assert await failure(change) == "unsupported"
            assert requests(fixture.workspace, "session/set_mode") == []
            assert await driver.modes("first") == (_LISTED, "default")

    run(exercise)
