"""Serve every listed provider's sessions through its own process host.

The registry reads the provider manifests. Each provider gets one ProcessHost, built when its
first session needs it, which runs the connector programs that the composition root supplied.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from macpd import registry
from macpd.process import (
    ConnectorProgram,
    ConnectorSetup,
    ProcessHost,
    ProcessLimits,
    ProgramError,
    ProviderSetup,
)
from macpd.process.channel import Object
from macpd.process.host import LostListener
from macpd.process.routing import HostPrograms, RoutedProgram

from .adapter import (
    Check,
    Delivery,
    EventSink,
    Host,
    OpenDelivery,
    Opened,
    Recovered,
    Session,
    SessionAdapter,
    SessionSpec,
)
from .connector_client import ConnectorSessions


class _Unlisted:
    """The adapter of a session whose provider no package lists. It can neither run nor hold
    anything, so there is nothing to interrupt, close or change."""

    @staticmethod
    def _missing() -> ProgramError:
        return ProgramError("not-installed", "The session's provider is not installed.")

    async def check(self) -> Check:
        raise self._missing()

    async def open(self, spec: SessionSpec) -> Opened:
        raise self._missing()

    async def deliver(self, session: Session, delivery: Delivery, sink: EventSink) -> None:
        raise self._missing()

    async def interrupt(self, session: Session, delivery_id: str) -> bool:
        return False

    async def recover(
        self,
        session: Session,
        open_deliveries: Sequence[OpenDelivery],
        sink: EventSink,
    ) -> Recovered:
        raise self._missing()

    async def close(self, session: Session, *, forget: bool = False) -> None:
        return None

    async def set_permissions(self, session: Session, permissions: str) -> None:
        return None


class ProviderSessions:
    """Session adapters for the providers in the runtime's packages, one ProcessHost each."""

    def __init__(
        self,
        host: Host,
        connectors: Mapping[str, ConnectorProgram],
        *,
        release: Callable[[str], Awaitable[None]],
        packages: tuple[Path, ...] | None = None,
        limits: ProcessLimits,
        programs: Callable[[Mapping[str, Any]], Mapping[str, Path]] | None = None,
    ) -> None:
        self._host = host
        self._programs = programs
        self._connectors = dict(connectors)
        self._release = release
        self._packages = packages
        self._limits = limits
        self._providers: dict[str, ConnectorSessions] = {}
        self._owners: dict[str, str] = {}
        self._listeners: list[LostListener] = []

    @property
    def connector_ids(self) -> frozenset[str]:
        """The connector ids this runtime can run."""
        return frozenset(self._connectors)

    def on_lost(self, listener: LostListener) -> None:
        """Report sessions lost by any provider's programs, built now or later."""
        self._listeners.append(listener)
        for sessions in self._providers.values():
            sessions.processes.on_lost(listener)

    def _sessions(self, provider_id: str) -> ConnectorSessions | None:
        sessions = self._providers.get(provider_id)
        if sessions is not None:
            return sessions
        try:
            found = registry.located(provider_id, self._packages)
            if found is None:
                return None
            setup = ProviderSetup.from_manifest(*found)
        except ValueError:
            return None
        programs = self._programs
        processes = ProcessHost(
            self._host,
            ConnectorSetup(
                setup,
                self._connectors,
                self._limits,
                programs=None if programs is None else lambda: programs(setup.manifest),
            ),
            release=self._release,
        )
        sessions = ConnectorSessions(processes, self._host)
        for listener in self._listeners:
            processes.on_lost(listener)
        self._providers[provider_id] = sessions
        return sessions

    def processes(self, provider_id: str) -> ProcessHost | None:
        """The provider's process host, or None when no package lists a runnable manifest."""
        sessions = self._sessions(provider_id)
        return None if sessions is None else sessions.processes

    def client(self, spec: SessionSpec, provider_id: str) -> SessionAdapter:
        sessions = self._sessions(provider_id)
        if sessions is None:
            return _Unlisted()
        self._owners[spec["id"]] = provider_id
        return sessions.client(spec)

    async def reap_session(self, session_id: str) -> None:
        """Release a session's program side, or only its host side if it got no client."""
        sessions = self._providers.get(self._owners.get(session_id, ""))
        if sessions is None:
            await self._release(session_id)
        else:
            await sessions.reap_session(session_id)

    async def close(self) -> None:
        """Stop every provider's programs."""
        for sessions in list(self._providers.values()):
            await sessions.processes.close()


class ProviderPrograms:
    """The capability router's way to each served provider's programs, through its own host."""

    def __init__(self, providers: ProviderSessions) -> None:
        self._providers = providers

    def _programs(self, manifest: Object) -> HostPrograms:
        processes = self._providers.processes(str(manifest.get("id")))
        if processes is None:
            raise ProgramError("unsupported", "This service does not run that provider.")
        return HostPrograms(processes)

    async def provider(self, manifest: Object, /) -> RoutedProgram:
        return await self._programs(manifest).provider(manifest)

    async def connector(self, manifest: Object, session: str | None, /) -> RoutedProgram:
        return await self._programs(manifest).connector(manifest, session)
