"""Own the event loop and process lifecycle for an opt-in managed service."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any, TypeVar

from macpd import registry
from macpd.ledger import Ledger
from macpd.process import ConnectorProgram, ProcessLimits, ProgramError
from macpd.registry import CapabilityRouter, Waker
from macpd.registry import manifests as provider_manifests
from macpd.registry import programs as provider_programs
from macpd.registry.wake import CAPABILITY as WAKE
from macpd.store.kernel import Object, Store
from macpd.store.wire import WireError

from .adapter import Host, SessionAdapter, StdioServer
from .host import ManagedHost
from .limits import QUIT_GRACE
from .manager import SessionManager
from .providers import ProviderPrograms, ProviderSessions

T = TypeVar("T")
_LOG = logging.getLogger(__name__)


def _waker(
    store: Store, providers: ProviderSessions, packages: tuple[Path, ...] | None
) -> Waker | None:
    """Wake through every served provider whose manifest declares Wake and whose connector
    this runtime can run."""
    manifests = {
        provider_id: manifest
        for provider_id, manifest in registry.load(packages).items()
        if WAKE in manifest["capabilities"]
        and manifest["connector"]["id"] in providers.connector_ids
    }
    if not manifests:
        return None
    router = CapabilityRouter(store, ProviderPrograms(providers), manifests.get)
    return Waker(store, router, manifests)


def _recorded_programs(store: Store, host: Host, manifest: Mapping[str, Any]) -> dict[str, Path]:
    """The provider's recorded programs for a connector start.
    Each record left out is logged without its path. A record in the earlier identity format
    that still names its file is re-recorded. When a recorded program's file has changed, the
    provider's programs are detected again, as an owner listing does, and the new records are
    used. A changed program that does not pass detection again stops the start with its own
    reason, so it is never reported as not installed.
    """
    changed: set[str] = set()

    def log(name: str, reason: str) -> None:
        host.log(
            "Recorded provider program unusable",
            fields={"provider": manifest["id"], "program": name, "reason": reason},
        )

    def dropped(name: str, reason: str) -> None:
        if reason == "changed":
            changed.add(name)
        log(name, reason)

    programs = registry.recorded_programs(store, manifest, dropped=dropped, upgrade=True)
    if not changed:
        return programs
    with store.condition:
        found = provider_programs.redetect_programs(
            store, manifest, changed, provider_manifests.trusted_tool_dirs(), Path.home()
        )
    if not found:
        raise ProgramError("program-changed")
    host.log(
        "Recorded provider programs detected again",
        fields={"provider": manifest["id"], "programs": sorted(changed)},
    )
    return registry.recorded_programs(store, manifest, dropped=log)


@dataclass(frozen=True)
class SessionConfig:
    """Configure either an in-process driver or connector programs for this service.

    ``connectors`` are the connector programs the process host can run, by connector id.
    ``providers`` are the provider packages to serve; None means the built-in providers.
    """

    scratch_root: Path
    driver: Callable[[Host], SessionAdapter] | None = None
    tick_seconds: float = 0.05
    connectors: Mapping[str, ConnectorProgram] | None = None
    providers: tuple[Path, ...] | None = None
    limits: ProcessLimits = field(default_factory=ProcessLimits)

    def __post_init__(self) -> None:
        if not isfinite(self.tick_seconds) or self.tick_seconds <= 0:
            raise ValueError("Managed session ticks must have a positive interval.")
        if (self.driver is None) == (self.connectors is None):
            raise ValueError("Managed sessions need exactly one of a driver or connectors.")


class SessionRuntime:
    def __init__(
        self,
        config: SessionConfig,
        store: Store,
        agent_ops_server: Callable[[str], StdioServer],
        revoke_agent_ops: Callable[[str], None],
    ) -> None:
        self._config = config
        self._store = store
        self._agent_ops_server = agent_ops_server
        self._revoke_agent_ops = revoke_agent_ops
        self._started: Future[None] = Future()
        self._finished: Future[None] = Future()
        self._gate = threading.Lock()
        self._accepting = False
        self._startup_interrupted = threading.Event()
        self._calls: set[asyncio.Task[object]] = set()
        self._thread = threading.Thread(target=self._run, name="macpd-sessions")
        self._thread.start()
        try:
            self._started.result()
        except BaseException:
            self._startup_interrupted.set()
            if self._thread.is_alive() and hasattr(self, "_loop"):
                try:
                    self._loop.call_soon_threadsafe(self._interrupt_startup)
                except RuntimeError:
                    pass
            self._thread.join()
            raise
        self._accepting = True

    @property
    def connectors(self) -> frozenset[str] | None:
        """The connector ids this runtime can run, or None when an in-process driver serves."""
        connectors = self._config.connectors
        return None if connectors is None else frozenset(connectors)

    @property
    def providers(self) -> tuple[Path, ...] | None:
        """The provider packages this runtime serves; None means the built-in providers."""
        return self._config.providers

    def _levels(self, provider_id: str) -> tuple[Object, ...]:
        """The permission levels of one of the providers this runtime serves."""
        return registry.permission_levels(registry.provider(provider_id, self._config.providers))

    def _keepalive(self, provider_id: str) -> Object | None:
        """The keepalive policy of one of the providers this runtime serves."""
        return registry.keepalive_policy(registry.provider(provider_id, self._config.providers))

    def _interrupt_startup(self) -> None:
        if self._started.done():
            self._stopping.set()
        else:
            self._startup_task.cancel()

    def call(self, operation: Callable[[SessionManager], Awaitable[T]]) -> T:
        """Bridge a synchronous connection thread to the manager's event loop."""
        with self._gate:
            if not self._accepting:
                raise self._maintenance()
            future = asyncio.run_coroutine_threadsafe(self._invoke(operation), self._loop)
        try:
            return future.result()
        except CancelledError as error:
            raise self._maintenance() from error

    async def _invoke(self, operation: Callable[[SessionManager], Awaitable[T]]) -> T:
        task = asyncio.current_task()
        assert task is not None
        self._calls.add(task)
        try:
            with self._store.condition:
                if self._store.closed:
                    raise self._maintenance()
            return await operation(self._manager)
        finally:
            self._calls.discard(task)

    @staticmethod
    def _maintenance() -> WireError:
        return WireError(503, "maintenance", "The service is stopping.")

    def fence(self) -> None:
        with self._gate:
            self._accepting = False

    def close(self) -> None:
        self.fence()
        if self._thread.is_alive():
            try:
                self._loop.call_soon_threadsafe(self._stopping.set)
            except RuntimeError:
                # The loop can finish between the liveness check and the call.
                pass
        self._thread.join()
        self._finished.result()

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as error:
            if not self._started.done():
                self._started.set_exception(error)
            self._finished.set_exception(error)
        else:
            self._finished.set_result(None)

    async def _serve(self) -> None:
        self._stopping = asyncio.Event()
        startup_task = asyncio.current_task()
        assert startup_task is not None
        self._startup_task = startup_task
        self._loop = asyncio.get_running_loop()
        if self._startup_interrupted.is_set():
            raise asyncio.CancelledError
        self._loop.set_exception_handler(
            lambda _loop, _context: _LOG.warning("A managed session task failed.")
        )
        host = ManagedHost(
            self._config.scratch_root, self._agent_ops_server, self._revoke_agent_ops
        )
        providers: ProviderSessions | None = None
        self._waker: Waker | None = None
        try:
            connectors, driver = self._config.connectors, self._config.driver
            if connectors is not None:
                providers = ProviderSessions(
                    host,
                    connectors,
                    release=host.reap_session,
                    packages=self._config.providers,
                    limits=self._config.limits,
                    programs=lambda manifest: _recorded_programs(self._store, host, manifest),
                )
                self._manager = SessionManager(
                    Ledger(self._store),
                    providers.client,
                    reap=providers.reap_session,
                    levels=self._levels,
                    keepalive=self._keepalive,
                )
                providers.on_lost(self._manager.connector_lost)
                self._waker = _waker(self._store, providers, self._config.providers)
            else:
                assert driver is not None
                self._manager = SessionManager(
                    Ledger(self._store),
                    lambda _spec, _provider: driver(host),
                    reap=host.reap_session,
                    levels=self._levels,
                )
            await self._manager.recover()
            if self._waker is not None:
                self._waker.recover()
            progress = asyncio.create_task(self._progress())
            self._started.set_result(None)
            await self._stopping.wait()
            await self._shutdown(progress)
        finally:
            try:
                if self._waker is not None:
                    await self._waker.close()
                if providers is not None:
                    await providers.close()
            finally:
                await host.close()

    async def _progress(self) -> None:
        while True:
            await asyncio.sleep(self._config.tick_seconds)
            try:
                await self._manager.pulse()
            except Exception:
                # Resume from durable intake and handoff records after a failed tick.
                _LOG.warning("A managed session tick failed and will be retried.")
            if self._waker is not None:
                try:
                    self._waker.pulse()
                except Exception:
                    # Wakes are recorded durably, so the next tick picks them up.
                    _LOG.warning("A wake tick failed and will be retried.")

    async def _shutdown(self, progress: asyncio.Task[None]) -> None:
        # Let cancelled requests clean up while app-quit is recorded. An adapter
        # closing a partial open must not delay the active turns' grace or reaps.
        tasks: set[asyncio.Task[object]] = {progress, *self._calls}
        for task in tasks:
            task.cancel()

        grace = QUIT_GRACE.total_seconds()
        grace_end = self._loop.time() + grace
        shutdown = asyncio.create_task(self._manager.shutdown())
        tasks.add(shutdown)
        try:
            while self._manager._open_turns():
                # A quiet adapter's close can be suspended while another turn
                # needs its grace enforced. The manager reserves each reap once.
                await asyncio.sleep(min(self._config.tick_seconds, 0.05))
                tasks.add(asyncio.create_task(self._manager.pulse()))
                finished = {task for task in tasks if task.done()}
                tasks.difference_update(finished)
                for task in finished:
                    error = None if task.cancelled() else task.exception()
                    if error is not None:
                        _LOG.warning("A managed session shutdown task failed.")
                    if task is shutdown and isinstance(error, sqlite3.Error):
                        shutdown = asyncio.create_task(self._manager.shutdown())
                        tasks.add(shutdown)
                if self._loop.time() >= grace_end + grace and self._manager._open_turns():
                    raise TimeoutError("Managed turns did not settle during shutdown.")
            tasks.update(self._manager._tasks)
            if tasks:
                finished, _ = await asyncio.wait(
                    tasks,
                    timeout=max(0, grace_end - self._loop.time()),
                )
                for task in finished:
                    if not task.cancelled() and task.exception() is not None:
                        _LOG.warning("A managed session shutdown task failed.")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=grace)
