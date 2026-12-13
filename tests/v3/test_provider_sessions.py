"""Registry providers served through one process host each, with real fake-connector processes."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from functools import wraps
from uuid import uuid4

import pytest
from conformance.connectors import ManagedTestHost, fake_package, fake_program

from macpd.process import ProcessLimits, ProgramError
from macpd.sessions.providers import ProviderSessions

_QUICK = {"request_timeout": 5.0, "initialize_timeout": 5.0, "shutdown_timeout": 2.0}


def asynchronous(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


def _spec(folder):
    return {
        "id": f"ses_{uuid4().hex}",
        "name": "example",
        "folder": folder,
        "profile": "neutral",
        "permissions": "ask",
        "model": None,
        "brief": None,
        "conversation": "direct-1",
    }


def _session(spec, native_id):
    return {
        "spec": spec,
        "kind": "managed",
        "native_id": native_id,
        "state": "ready",
        "tool_version": None,
        "has_completed_turn": False,
    }


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _wait(condition, description, timeout=5):
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(poll(), timeout)
    except asyncio.TimeoutError:
        raise AssertionError(f"Timed out waiting for {description}") from None


@asynccontextmanager
async def _providers(tmp_path, *packages, release=None, programs=None):
    host = ManagedTestHost(tmp_path)
    providers = ProviderSessions(
        host,
        {"fake": fake_program()},
        release=release or host.release,
        packages=packages,
        limits=ProcessLimits(**_QUICK),
        programs=programs,
    )
    try:
        yield host, providers
    finally:
        await providers.close()
        await host.close()


def _control(tmp_path):
    control = tmp_path / "control"
    control.mkdir(exist_ok=True)
    return control


@asynchronous
async def test_each_provider_gets_its_own_programs(tmp_path):
    control = _control(tmp_path)
    one = fake_package(tmp_path / "one", control=control)
    two = fake_package(tmp_path / "two", control=control, id="example-other")
    async with _providers(tmp_path, one, two) as (host, providers):
        assert providers.connector_ids == frozenset({"fake"})
        for provider_id in ("example-agent", "example-other"):
            client = providers.client(_spec(tmp_path), provider_id)
            assert (await client.check())["state"] == "ready"
        assert [launch[0] for launch in host.launches] == [
            "connector:example-agent:fake",
            "connector:example-other:fake",
        ]
        # A second session of the same provider shares its program.
        assert (await providers.client(_spec(tmp_path), "example-agent").check())["state"] == (
            "ready"
        )
        assert len(host.launches) == 2


@asynchronous
async def test_an_unlisted_provider_is_not_installed(tmp_path):
    package = fake_package(tmp_path, control=_control(tmp_path))
    async with _providers(tmp_path, package) as (host, providers):
        spec = _spec(tmp_path)
        client = providers.client(spec, "example-missing")
        for operation in (client.check(), client.open(spec)):
            with pytest.raises(ProgramError) as raised:
                await operation
            assert raised.value.code == "not-installed"
        session = _session(spec, "native")
        with pytest.raises(ProgramError) as raised:
            await client.deliver(session, {"id": "delivery"}, None)
        assert raised.value.code == "not-installed"
        with pytest.raises(ProgramError) as raised:
            await client.recover(session, [], None)
        assert raised.value.code == "not-installed"
        assert await client.interrupt(session, "delivery") is False
        assert await client.close(session) is None
        assert host.launches == []


@asynchronous
async def test_a_provider_whose_command_cannot_resolve_is_not_installed(tmp_path):
    package = fake_package(tmp_path, command={"executable": "bin/missing"})
    async with _providers(tmp_path, package) as (host, providers):
        with pytest.raises(ProgramError) as raised:
            await providers.client(_spec(tmp_path), "example-agent").check()
        assert raised.value.code == "not-installed"
        assert host.launches == []


@asynchronous
async def test_a_connector_the_host_cannot_run_is_not_installed(tmp_path):
    package = fake_package(tmp_path, connector={"id": "other", "settings": {}})
    async with _providers(tmp_path, package) as (host, providers):
        with pytest.raises(ProgramError) as raised:
            await providers.client(_spec(tmp_path), "example-agent").check()
        assert raised.value.code == "not-installed"
        assert host.launches == []


@asynchronous
async def test_reaping_a_session_without_a_client_releases_only_the_host_side(tmp_path):
    released = []

    async def release(session_id):
        released.append(session_id)

    package = fake_package(tmp_path, control=_control(tmp_path))
    async with _providers(tmp_path, package, release=release) as (host, providers):
        await providers.reap_session("ses_unknown")
        spec = _spec(tmp_path)
        client = providers.client(spec, "example-agent")
        await client.open(spec)
        await providers.reap_session(spec["id"])
        assert released == ["ses_unknown", spec["id"]]
        (program,) = providers._providers["example-agent"].processes.programs.values()
        assert (await program.request("fake/state", {}))["closed"] == [
            {"sessionId": spec["id"], "forget": False}
        ]


@asynchronous
async def test_a_listener_registered_before_any_client_sees_a_crash(tmp_path):
    lost = []

    async def listener(session_ids, reason):
        lost.append((session_ids, reason))

    package = fake_package(tmp_path, control=_control(tmp_path))
    async with _providers(tmp_path, package) as (host, providers):
        providers.on_lost(listener)
        spec = _spec(tmp_path)
        await providers.client(spec, "example-agent").open(spec)
        program = providers._providers["example-agent"].processes.bound(spec["id"])
        with pytest.raises(ProgramError):
            await program.request("fake/misbehave", {"action": "crash"})
        await _wait(lambda: lost, "a lost report")
        assert lost == [(frozenset({spec["id"]}), "stream-invalid")]
        # A listener added once the provider's host exists is attached to it too.
        later = []

        async def late(session_ids, reason):
            later.append(session_ids)

        providers.on_lost(late)
        again = _spec(tmp_path)
        await providers.client(again, "example-agent").open(again)
        program = providers._providers["example-agent"].processes.bound(again["id"])
        with pytest.raises(ProgramError):
            await program.request("fake/misbehave", {"action": "crash"})
        await _wait(lambda: later, "a second lost report")
        assert later == [frozenset({again["id"]})]


@asynchronous
async def test_close_stops_every_providers_programs(tmp_path):
    control = _control(tmp_path)
    one = fake_package(tmp_path / "one", control=control)
    two = fake_package(tmp_path / "two", control=control, id="example-other")
    async with _providers(tmp_path, one, two) as (host, providers):
        for provider_id in ("example-agent", "example-other"):
            await providers.client(_spec(tmp_path), provider_id).check()
        pids = [
            program.pid
            for sessions in providers._providers.values()
            for program in sessions.processes.programs.values()
        ]
        assert len(pids) == 2
        await providers.close()
        await _wait(lambda: not any(_alive(pid) for pid in pids), "every program to exit")
        assert all(not sessions.processes.programs for sessions in providers._providers.values())


@asynchronous
async def test_recorded_programs_are_read_at_each_connector_start(tmp_path):
    package = fake_package(tmp_path, control=_control(tmp_path))
    seen = []

    def programs(manifest):
        seen.append(manifest["id"])
        return {}

    async with _providers(tmp_path, package, programs=programs) as (host, providers):
        client = providers.client(_spec(tmp_path), "example-agent")
        assert (await client.check())["state"] == "ready"
        assert (await client.check())["state"] == "ready"
        assert seen == ["example-agent"]
        processes = providers.processes("example-agent")
        assert processes is not None
        for program in list(processes.programs.values()):
            await processes.stop(program)
        assert (await client.check())["state"] == "ready"
        assert seen == ["example-agent", "example-agent"]
        assert len(host.launches) == 2
