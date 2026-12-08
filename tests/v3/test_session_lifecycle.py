"""The opt-in runtime owns startup, progress, and shutdown on one event loop."""

import asyncio
import os
import socket
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import pytest
from conformance.connectors import fake_package, fake_program

from macpd.api.service import Service
from macpd.sessions import manager as manager_module
from macpd.sessions import runtime as runtime_module
from macpd.sessions.drivers.fake import FakeAdapter
from macpd.sessions.manager import SessionManager
from macpd.sessions.runtime import SessionConfig
from macpd.store.wire import WireError
from macpd.store.workspace import bootstrap_workspace, connect


@pytest.fixture
def managed_service_home():
    # Keep the absolute socket path below the Unix path limit and inside the worktree.
    cache = Path(".pytest_cache").resolve()
    cache.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="ls-", dir=cache) as root:
        path = Path(root)
        yield bootstrap_workspace(path / "w"), SessionConfig(path / "scratch", FakeAdapter)


def test_recovery_precedes_accept_and_ticks_retry(monkeypatch, managed_service_home):
    workspace, config = managed_service_home
    recovering, release, advanced = Event(), Event(), Event()
    loops = []
    ticks = 0
    recover = SessionManager.recover

    async def delayed_recovery(self):
        loops.append(asyncio.get_running_loop())
        recovering.set()
        assert await asyncio.to_thread(release.wait, 3)
        await recover(self)

    async def flaky_tick(self):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise sqlite3.OperationalError("test tick failure")
        advanced.set()

    monkeypatch.setattr(SessionManager, "recover", delayed_recovery)
    monkeypatch.setattr(SessionManager, "pulse", flaky_tick)
    path = workspace.path / "macpd.sock"
    with ThreadPoolExecutor() as executor:
        starting = executor.submit(Service, workspace, sessions=config)
        try:
            assert recovering.wait(3)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                with pytest.raises(ConnectionRefusedError):
                    connection.connect(str(path))
        finally:
            release.set()
        with starting.result(timeout=3) as service:
            assert service.socket_path == path
            assert advanced.wait(3)

            async def owner_loop(manager):
                assert manager.store is service._store
                return asyncio.get_running_loop()

            assert service._server.sessions.call(owner_loop) == loops[0]
            assert len(loops) == 1
            assert ticks >= 2


def test_failed_recovery_releases_socket_and_writer(monkeypatch, managed_service_home):
    workspace, config = managed_service_home

    async def failed_recovery(self):
        raise RuntimeError("test recovery failure")

    with monkeypatch.context() as patch:
        patch.setattr(SessionManager, "recover", failed_recovery)
        with pytest.raises(RuntimeError, match="test recovery failure"):
            Service(workspace, sessions=config)
    assert not (workspace.path / "macpd.sock").exists()
    with Service(workspace, sessions=config) as service:
        assert service.socket_path.is_socket()


def test_concurrent_stop_fences_runtime_until_cleanup(monkeypatch, managed_service_home):
    workspace, config = managed_service_home
    shutting_down, release = Event(), Event()
    shutdown = SessionManager.shutdown

    async def delayed_shutdown(self):
        shutting_down.set()
        assert await asyncio.to_thread(release.wait, 3)
        await shutdown(self)

    monkeypatch.setattr(SessionManager, "shutdown", delayed_shutdown)
    service = Service(workspace, sessions=config)
    runtime = service._server.sessions
    with ThreadPoolExecutor() as executor:
        stopping = executor.submit(service.stop)
        try:
            assert shutting_down.wait(3)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                with pytest.raises(ConnectionRefusedError):
                    connection.connect(str(service.socket_path))
            with pytest.raises(WireError) as error:
                runtime.call(lambda manager: manager.pump())
            assert error.value.code == "maintenance"
            with pytest.raises(BlockingIOError):
                Service(workspace)
            again = executor.submit(service.stop)
            assert not again.done()
        finally:
            release.set()
        stopping.result(timeout=3)
        again.result(timeout=3)
    assert not service.socket_path.exists()
    with Service(workspace) as restarted:
        assert restarted._server.sessions is None


def test_hung_quiet_driver_close_preserves_active_app_quit(monkeypatch, managed_service_home):
    workspace, config = managed_service_home
    quiet_closing, quiet_cancelled, handed = Event(), Event(), Event()

    class SlowClose(FakeAdapter):
        async def deliver(self, session, delivery, sink):
            await super().deliver(session, delivery, sink)
            handed.set()

        async def close(self, session, *, forget=False):
            if session["spec"]["name"] == "quiet":
                quiet_closing.set()
                try:
                    await asyncio.Future()
                finally:
                    quiet_cancelled.set()
            await super().close(session, forget=forget)

    grace = timedelta(milliseconds=250)
    monkeypatch.setattr(runtime_module, "QUIT_GRACE", grace)
    monkeypatch.setattr(manager_module, "QUIT_GRACE", grace)
    config = SessionConfig(config.scratch_root, SlowClose)
    service = Service(workspace, sessions=config)
    with service:
        service.ensure_direct_endpoint("worker-quiet", "quiet", "topic-quiet", guided=True)
        service.ensure_direct_endpoint("worker-active", "active", "topic-active", guided=True)

        async def open_sessions(manager):
            with manager.store.condition:
                owner = manager.store.authenticate(workspace.human.token)
            for name in ("quiet", "active"):
                await manager.create(
                    owner,
                    endpoint=f"worker-{name}",
                    conversation=name,
                    name=name,
                    folder=workspace.path,
                    connector="macp.claude-code",
                )
            with manager.store.condition:
                manager.store.post(
                    owner,
                    {
                        "idempotencyKey": "active-request",
                        "intent": "ask",
                        "mentions": [],
                        "destination": {
                            "kind": "direct",
                            "conversationId": "active",
                            "topicId": "topic-active",
                        },
                        "body": {"text": "Read the test file"},
                    },
                    frozenset(),
                )

        service._server.sessions.call(open_sessions)
        assert handed.wait(3)

    assert quiet_closing.is_set()
    assert quiet_cancelled.is_set()
    assert not service.socket_path.exists()
    database = connect(workspace.path)
    try:
        row = database.execute("SELECT state, failure FROM deliveries").fetchone()
        assert tuple(row) == ("failed", "app-quit")
    finally:
        database.close()


def test_stop_bounds_partial_open_cleanup(monkeypatch, managed_service_home):
    workspace, config = managed_service_home
    opening, cleanup, cancelled = Event(), Event(), Event()

    class SlowPartialOpen(FakeAdapter):
        async def open(self, spec):
            opening.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await self.close({"spec": spec})
                raise

        async def close(self, session, *, forget=False):
            cleanup.set()
            try:
                await asyncio.sleep(3)
            finally:
                cancelled.set()

    monkeypatch.setattr(runtime_module, "QUIT_GRACE", timedelta(milliseconds=100))
    config = SessionConfig(config.scratch_root, SlowPartialOpen)
    with Service(workspace, sessions=config) as service:
        service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)

        async def start(manager):
            with manager.store.condition:
                owner = manager.store.authenticate(workspace.human.token)
            return await manager.create(
                owner,
                endpoint="worker",
                conversation="direct",
                name="Partial open",
                folder=workspace.path,
                connector="macp.claude-code",
            )

        with ThreadPoolExecutor() as executor:
            starting = executor.submit(service._server.sessions.call, start)
            assert opening.wait(3)
            stopping = executor.submit(service.stop)
            assert cleanup.wait(3)
            stopping.result(timeout=2)
            with pytest.raises(WireError) as error:
                starting.result(timeout=2)
            assert error.value.code == "maintenance"

    assert cancelled.is_set()
    assert not service.socket_path.exists()


def test_session_config_takes_exactly_one_driver_source(tmp_path):
    connectors = {"fake": fake_program()}
    providers = (fake_package(tmp_path, control=tmp_path),)
    assert SessionConfig(tmp_path, FakeAdapter).driver is FakeAdapter
    config = SessionConfig(tmp_path, connectors=connectors, providers=providers)
    assert (config.connectors, config.providers) == (connectors, providers)
    assert SessionConfig(tmp_path, connectors=connectors).providers is None
    with pytest.raises(ValueError):
        SessionConfig(tmp_path)
    with pytest.raises(ValueError):
        SessionConfig(tmp_path, FakeAdapter, connectors=connectors)


def test_connector_runtime_opens_a_session_and_stops_its_program(managed_service_home):
    workspace, config = managed_service_home
    control = config.scratch_root.parent / "control"
    control.mkdir()
    config = SessionConfig(
        config.scratch_root,
        connectors={"fake": fake_program()},
        providers=(fake_package(config.scratch_root.parent, control=control),),
    )
    with Service(workspace, sessions=config) as service:
        service.ensure_direct_endpoint("worker", "direct", "topic", guided=True)

        async def start(manager):
            with manager.store.condition:
                owner = manager.store.authenticate(workspace.human.token)
            row = await manager.create(
                owner,
                endpoint="worker",
                conversation="direct",
                name="Connector session",
                folder=workspace.path,
                connector="example-agent",
            )
            program = manager._drivers[row["id"]]._processes.bound(row["id"])
            return row["state"], row["native_id"], row["id"], program.pid

        state, native_id, session_id, pid = service._server.sessions.call(start)
        assert (state, native_id) == ("ready", f"fake-{session_id}")
        os.kill(pid, 0)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        pytest.fail("The connector program outlived the service")
