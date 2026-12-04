"""Resolve the session adapter factories explicitly enabled by a host."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from macpd.sessions.adapter import Host, SessionAdapter


def registry(
    drivers: Mapping[str, Callable[[Host], SessionAdapter]] | None = None,
    *,
    enable_fake: bool = False,
) -> dict[str, Callable[[Host], SessionAdapter]]:
    """Return factories keyed by driver ID. A production registry excludes the fake."""
    enabled = dict(drivers or {})
    if "fake" in enabled:
        raise ValueError("Use the explicit enable_fake flag to register the fake driver.")
    if enable_fake:
        from .fake import FakeAdapter

        enabled["fake"] = FakeAdapter
    return enabled
