"""Program specifications: provider setup, connector programs and their launch commands."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .limits import ProcessLimits

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0

ProcessScope = Literal["provider", "session"]
_SCOPES: tuple[ProcessScope, ...] = ("provider", "session")


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class Command:
    """An absolute executable and its arguments. Never looked up on PATH."""

    executable: Path
    args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.executable.is_absolute():
            raise ValueError("A program executable must be an absolute path.")
        if not all(isinstance(arg, str) for arg in self.args):
            raise ValueError("Program arguments must be strings.")


@dataclass(frozen=True)
class ConnectorRef:
    """A connector id and its settings, passed to the connector without being read."""

    id: str
    settings: Mapping[str, object] | None = None

    def wire(self) -> dict[str, object]:
        wire: dict[str, object] = {"id": self.id}
        if self.settings is not None:
            wire["settings"] = dict(self.settings)
        return wire


@dataclass(frozen=True)
class ConnectorProgram:
    id: str
    command: Command

    @classmethod
    def from_package(
        cls, id: str, package: Path, command_block: Mapping[str, Any]
    ) -> ConnectorProgram:
        return cls(id, resolve_command(package, command_block))


def _connector_ref(value: object) -> ConnectorRef:
    if not isinstance(value, Mapping) or not isinstance(value.get("id"), str):
        raise ValueError("The manifest connector must name a connector id.")
    settings = value.get("settings")
    if settings is not None and not isinstance(settings, Mapping):
        raise ValueError("The manifest connector settings must be an object.")
    return ConnectorRef(value["id"], settings)


def _capabilities(value: object) -> dict[str, tuple[int, int]]:
    if not isinstance(value, Mapping):
        raise ValueError("The manifest capabilities must be an object.")
    capabilities = {}
    for name, version in value.items():
        if (
            not isinstance(name, str)
            or not isinstance(version, Mapping)
            or not _integer(version.get("major"))
            or not _integer(version.get("minor"))
        ):
            raise ValueError("Each manifest capability needs a major and minor version.")
        capabilities[name] = (version["major"], version["minor"])
    return capabilities


@dataclass(frozen=True)
class ProviderSetup:
    id: str
    min_minor: int
    connector: ConnectorRef
    command: Command | None
    process_scope: ProcessScope
    capabilities: Mapping[str, tuple[int, int]]
    # The manifest this setup was read from, for the capability router. Empty when built by hand.
    manifest: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @classmethod
    def from_manifest(
        cls, manifest: Mapping[str, Any], package: Path | None = None
    ) -> ProviderSetup:
        """Read a schema-valid provider manifest. Its command resolves inside the package."""
        provider_id = manifest.get("id")
        if not isinstance(provider_id, str):
            raise ValueError("The manifest must name a provider id.")
        api = manifest.get("providerApi")
        if (
            not isinstance(api, Mapping)
            or api.get("major") != PROTOCOL_MAJOR
            or not _integer(api.get("minMinor"))
        ):
            raise ValueError("The manifest providerApi is unsupported.")
        scope = manifest.get("processScope", "provider")
        if scope not in _SCOPES:
            raise ValueError("The manifest processScope is unknown.")
        command = None
        block = manifest.get("command")
        if block is not None:
            if package is None:
                raise ValueError("A manifest command needs its provider package.")
            if not isinstance(block, Mapping):
                raise ValueError("The manifest command must be an object.")
            command = resolve_command(package, block)
        return cls(
            id=provider_id,
            min_minor=api["minMinor"],
            connector=_connector_ref(manifest.get("connector")),
            command=command,
            process_scope=scope,
            capabilities=_capabilities(manifest.get("capabilities", {})),
            manifest=manifest,
        )


@dataclass(frozen=True)
class ConnectorSetup:
    """One provider and the connector programs installed for it, by connector id."""

    provider: ProviderSetup
    connectors: Mapping[str, ConnectorProgram]
    limits: ProcessLimits = field(default_factory=ProcessLimits)
    # The provider's recorded programs by bare name, read again at each connector start.
    programs: Callable[[], Mapping[str, Path]] | None = field(default=None, compare=False)


def resolve_command(package: Path, block: Mapping[str, Any]) -> Command:
    """Resolve a command block to an executable regular file inside the package."""
    executable = block.get("executable")
    args = block.get("args", [])
    if not isinstance(executable, str) or not executable or Path(executable).is_absolute():
        raise ValueError("The command executable must be a relative path inside its package.")
    if not isinstance(args, (list, tuple)) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("The command arguments must be strings.")
    try:
        root = package.resolve(strict=True)
        target = (root / executable).resolve(strict=True)
        info = target.stat()
    except (OSError, RuntimeError):
        raise ValueError("The command executable does not exist.") from None
    if not target.is_relative_to(root):
        raise ValueError("The command executable must stay inside its package.")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The command executable must be a regular file.")
    if not os.access(target, os.X_OK):
        raise ValueError("The command executable is not executable.")
    return Command(target, tuple(args))
