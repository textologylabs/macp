"""Reach a process host's programs from the capability router."""

from __future__ import annotations

from collections.abc import Mapping

from macpd.registry import ProgramError as CapabilityError
from macpd.registry.capabilities import METHOD_NOT_FOUND

from .channel import Object
from .host import MethodNotFound, ProcessHost, Program, ProgramError


class RoutedProgram:
    """A running program as the capability router sees it."""

    def __init__(self, program: Program) -> None:
        self._program = program

    @property
    def capabilities(self) -> Mapping[str, Object]:
        return {
            name: {"major": major, "minor": minor}
            for name, (major, minor) in self._program.capabilities.items()
        }

    async def request(self, method: str, params: Object, /) -> Object:
        try:
            return await self._program.request(method, params)
        except MethodNotFound:
            raise CapabilityError(METHOD_NOT_FOUND, "Method not found") from None


class HostPrograms:
    """The router's way to one provider's programs, started on demand by its process host.

    The process host serves one provider, so a manifest for any other provider is refused.
    """

    def __init__(self, processes: ProcessHost) -> None:
        self._processes = processes

    def _check(self, manifest: Object) -> None:
        if manifest.get("id") != self._processes.setup.provider.id:
            raise ProgramError("unsupported", "This service does not run that provider.")

    async def provider(self, manifest: Object, /) -> RoutedProgram:
        self._check(manifest)
        return RoutedProgram(await self._processes.provider_program())

    async def connector(self, manifest: Object, session: str | None, /) -> RoutedProgram:
        """The connector serving the session, or the manifest's connector in provider scope."""
        self._check(manifest)
        if session is not None:
            bound = self._processes.bound(session)
            if bound is not None:
                return RoutedProgram(bound)
        setup = self._processes.setup.provider
        if setup.process_scope == "session":
            raise ProgramError("unsupported", "A session-scoped connector needs its session.")
        return RoutedProgram(
            await self._processes.connector_program(setup.connector, session or "")
        )
