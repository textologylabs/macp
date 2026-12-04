"""Resolve the session adapter factories explicitly enabled by a host."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from macpd.sessions.adapter import Host, SessionAdapter

if TYPE_CHECKING:
    from .acp import AcpLaunch


def registry(
    drivers: Mapping[str, Callable[[Host], SessionAdapter]] | None = None,
    *,
    acp: AcpLaunch | None = None,
    enable_fake: bool = False,
) -> dict[str, Callable[[Host], SessionAdapter]]:
    """Return factories keyed by driver ID. A production registry excludes the fake."""
    enabled = dict(drivers or {})
    if acp is not None:
        from .acp import AcpDriver

        if "acp" in enabled:
            raise ValueError("Supply one ACP driver configuration.")
        enabled["acp"] = lambda host: AcpDriver(host, acp)
    if "fake" in enabled:
        raise ValueError("Use the explicit enable_fake flag to register the fake driver.")
    if enable_fake:
        from .fake import FakeAdapter

        enabled["fake"] = FakeAdapter
    return enabled
