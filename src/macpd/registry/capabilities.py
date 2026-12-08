"""Capability routing and the answer to "what can this endpoint do".

Capabilities are an open set keyed by name, each with its own version. A provider declares the
ones it has in its manifest. The router knows no capability by name: it finds the endpoint's
provider, checks the declaration and sends ``capability/<name>/<verb>`` to the provider's own
program if that program implements it, or else to the connector serving the session. A new
capability therefore needs nothing here beyond this routing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Protocol, TypeAlias

from macpd.store.kernel import Object, Store
from macpd.store.wire import missing

from . import manifests

METHOD_NOT_FOUND = -32601
_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_VERB = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")

Manifests: TypeAlias = Callable[[str], Object | None]


class CapabilityAbsent(Exception):
    """The endpoint's provider and connector do not implement the capability."""


class ProgramError(Exception):
    """A program answered a request with a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Program(Protocol):
    """A running provider or connector program, after its ``initialize`` answer."""

    @property
    def capabilities(self) -> Mapping[str, Object]: ...

    async def request(self, method: str, params: Object, /) -> Object: ...


class Programs(Protocol):
    """How the router reaches programs. The process host implements it."""

    async def provider(self, manifest: Object, /) -> Program: ...

    async def connector(self, manifest: Object, session: str | None, /) -> Program: ...


def _provider_id(store: Store, endpoint: str) -> str | None:
    """The provider that started or attested the endpoint, if any."""
    row = store.row("SELECT trust, attested_by FROM endpoints WHERE id = ?", endpoint)
    if row is None:
        raise missing()
    return row["attested_by"] if row["trust"] == "verified" else None


def _session(store: Store, endpoint: str) -> str | None:
    row = store.row(
        "SELECT id FROM sessions WHERE endpoint = ? ORDER BY rowid DESC LIMIT 1", endpoint
    )
    return None if row is None else str(row["id"])


def _declared(manifest: Object | None) -> dict[str, Object]:
    if manifest is None:
        return {}
    return {
        name: {"major": version["major"], "minor": version["minor"]}
        for name, version in sorted(manifest["capabilities"].items())
    }


def endpoint_capabilities(
    store: Store, endpoint: str, lookup: Manifests = manifests.provider
) -> Object:
    """Which capabilities the endpoint's provider and connector have, with their versions.

    The provider's manifest declares them, including those its connector serves. An endpoint
    with no provider, or whose provider is no longer listed, has none. The caller holds the
    store's condition.
    """
    provider_id = _provider_id(store, endpoint)
    manifest = None if provider_id is None else lookup(provider_id)
    answer: Object = {"endpointId": endpoint, "capabilities": _declared(manifest)}
    if manifest is not None:
        answer["provider"] = manifest["id"]
    return answer


class CapabilityRouter:
    """Send ``capability/*`` calls for an endpoint to the program that implements them."""

    def __init__(
        self, store: Store, programs: Programs, lookup: Manifests = manifests.provider
    ) -> None:
        self.store = store
        self.programs = programs
        self.lookup = lookup

    def has(self, endpoint: str, capability: str) -> Object | None:
        """The declared version of a capability, or None when it is absent."""
        with self.store.condition:
            answer = endpoint_capabilities(self.store, endpoint, self.lookup)
        version: Object | None = answer["capabilities"].get(capability)
        return version

    async def call(self, endpoint: str, capability: str, verb: str, params: Object) -> Object:
        """Call ``capability/<capability>/<verb>``. Raise CapabilityAbsent when absent."""
        if not _NAME.fullmatch(capability) or not _VERB.fullmatch(verb):
            raise CapabilityAbsent(capability)
        with self.store.condition:
            provider_id = _provider_id(self.store, endpoint)
            session = _session(self.store, endpoint)
        manifest = None if provider_id is None else self.lookup(provider_id)
        if manifest is None or capability not in manifest["capabilities"]:
            raise CapabilityAbsent(capability)
        program = None
        if "command" in manifest:
            candidate = await self.programs.provider(manifest)
            if capability in candidate.capabilities:
                program = candidate
        if program is None:
            candidate = await self.programs.connector(manifest, session)
            if capability in candidate.capabilities:
                program = candidate
        if program is None:
            raise CapabilityAbsent(capability)
        try:
            return await program.request(f"capability/{capability}/{verb}", params)
        except ProgramError as error:
            if error.code == METHOD_NOT_FOUND:
                raise CapabilityAbsent(capability) from error
            raise
