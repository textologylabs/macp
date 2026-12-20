"""Keepalive: whether, and how often, the core checks that a session's agent session lives.

A provider pack that declares the ``keepalive`` capability also declares a ``keepalive``
policy block: ``intervalSeconds`` between checks and ``onIdle``, what follows when the
agent session is gone. The connector answers each check from its own state; a check never
prompts the agent.
"""

from __future__ import annotations

from macpd.store.kernel import Object

CAPABILITY = "keepalive"


def keepalive_policy(manifest: Object | None) -> Object | None:
    """The pack's keepalive policy, or None when it declares no keepalive or is unknown."""
    if manifest is None or CAPABILITY not in manifest.get("capabilities", {}):
        return None
    policy: Object | None = manifest.get("keepalive")
    return policy
