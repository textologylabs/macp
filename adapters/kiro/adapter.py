"""Kiro workspace steering for an explicitly selected native session."""

from macpd.adapters import HostIdentity, ManagedBrief, SteeringManager, SteeringPreview


def preview_steering(
    manager: SteeringManager,
    identity: HostIdentity,
    brief: ManagedBrief | None,
    *,
    previous: ManagedBrief | None = None,
) -> SteeringPreview:
    if identity.provider != "kiro":
        raise ValueError("Expected an exact Kiro identity")
    return manager.preview(
        identity,
        ".kiro/steering/agent-crowd.md",
        brief,
        previous=previous,
        scope="Selected Kiro workspace steering",
        version_control_exposure="The workspace steering file can be tracked and shared.",
        reload_instructions="Resume the exact Kiro session and verify the loaded guidance.",
    )
