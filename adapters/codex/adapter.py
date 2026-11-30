"""Codex calling identity discovery and workspace steering composition."""

from macp import codex_session
from macpd.adapters import HostIdentity, ManagedBrief, SteeringManager, SteeringPreview


def calling_identity() -> HostIdentity:
    binding = codex_session.calling_binding()
    if binding.scope is None:
        raise codex_session.SessionError("Codex installation scope is unavailable")
    return HostIdentity("codex", binding.scope, binding.host_id)


def preview_steering(
    manager: SteeringManager,
    identity: HostIdentity,
    brief: ManagedBrief | None,
    *,
    previous: ManagedBrief | None = None,
) -> SteeringPreview:
    if identity.provider != "codex":
        raise ValueError("Expected an exact Codex identity")
    return manager.preview(
        identity,
        "AGENTS.md",
        brief,
        previous=previous,
        scope="Selected Codex workspace AGENTS.md",
        version_control_exposure="AGENTS.md can be tracked and shared with the repository.",
        reload_instructions="Resume the exact Codex thread and verify the loaded guidance.",
    )
