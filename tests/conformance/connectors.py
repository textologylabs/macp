"""Shared helpers for the fake connector program and the process host."""

from __future__ import annotations

import dataclasses
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from macpd.agentops.credentials import SessionCredentials
from macpd.process import (
    Command,
    ConnectorProgram,
    ConnectorSetup,
    ProcessLimits,
    ProviderSetup,
)
from macpd.sessions.host import ManagedHost

FAKE = Path(__file__).resolve().parents[2] / "connectors" / "fake" / "fake_connector.py"


def fake_command(*args: str) -> Command:
    return Command(Path(sys.executable), ("-I", "-B", str(FAKE), *args))


def fake_program(*args: str) -> ConnectorProgram:
    return ConnectorProgram("fake", fake_command(*args))


def fake_manifest(*, control: Path | None = None, **overrides: object) -> dict[str, object]:
    """A provider manifest valid against contracts/v3/schemas/provider-manifest.json."""
    settings = {} if control is None else {"control": str(control)}
    manifest: dict[str, object] = {
        "id": "example-agent",
        "name": "Example agent",
        "publisher": "MACP tests",
        "version": "1.0.0",
        "icon": "glyph:terminal",
        "description": "A provider served by the fake connector program.",
        "notice": "Test fixture only.",
        "providerApi": {"major": 1, "minMinor": 0},
        "connector": {"id": "fake", "settings": settings},
        "requires": {},
        "capabilities": {},
        "setup": [],
    }
    manifest.update(overrides)
    return manifest


def fake_package(
    parent: Path, *, control: Path | None = None, name: str = "example-agent", **overrides: object
) -> Path:
    """A provider package folder holding `fake_manifest(...)` as its provider.json."""
    package = parent / name
    package.mkdir(parents=True)
    (package / "provider.json").write_text(json.dumps(fake_manifest(control=control, **overrides)))
    return package


def fake_setup(
    control: Path,
    *,
    scope: str = "provider",
    limits: ProcessLimits | None = None,
    provider_command: Command | None = None,
    connector_args: Sequence[str] = (),
    manifest: Mapping[str, object] | None = None,
    programs: Mapping[str, Path] | Callable[[], Mapping[str, Path]] | None = None,
) -> ConnectorSetup:
    """One provider served by the fake connector, controlled through `control`.

    `programs` stands in for the provider's recorded programs: a mapping, or a callable read at
    each connector start."""
    provider = ProviderSetup.from_manifest(
        fake_manifest(control=control, processScope=scope, **dict(manifest or {}))
    )
    if provider_command is not None:
        provider = dataclasses.replace(provider, command=provider_command)
    return ConnectorSetup(
        provider,
        {"fake": fake_program(*connector_args)},
        limits if limits is not None else ProcessLimits(),
        programs=programs if programs is None or callable(programs) else lambda: programs,
    )


def fake_provider_command(*args: str, settings: Mapping[str, object] | None = None) -> Command:
    """A fake provider program whose provider/connector answer names the fake connector."""
    extra = () if settings is None else ("--connector-settings", json.dumps(dict(settings)))
    return fake_command("--interfaces", "provider", "--connector-id", "fake", *extra, *args)


class ManagedTestHost:
    """A Host backed by a real ManagedHost under a test root. Records every launch."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.credentials = SessionCredentials()
        self.managed = ManagedHost(root / "scratch", self._descriptor, self.credentials.revoke)
        self.launches: list[tuple[str, Path, tuple[str, ...], Path, dict[str, str]]] = []
        self.logs: list[str] = []

    def _descriptor(self, session_id):
        return self.credentials.descriptor(session_id, self.root / "agent-ops.sock")

    async def launch(self, session_id, executable, args, *, cwd, env):
        self.launches.append((session_id, executable, tuple(args), cwd, dict(env)))
        return await self.managed.launch(session_id, executable, args, cwd=cwd, env=env)

    def scratch(self, session_id):
        return self.managed.scratch(session_id)

    def agent_ops_server(self, session_id):
        return self.managed.agent_ops_server(session_id)

    def now(self):
        return self.managed.now()

    def log(self, message, *, fields):
        self.logs.append(f"{message} {fields!r}")

    async def release(self, session_id):
        await self.managed.reap_session(session_id)

    async def close(self):
        await self.managed.close()
