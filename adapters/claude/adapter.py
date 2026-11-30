"""Claude Code calling identity discovery and managed workspace import."""

from pathlib import Path

from macp import claude_session
from macpd.adapters import HostIdentity, ManagedBrief, SteeringManager, SteeringPreview

_BRIEF_PATH = ".claude/macp-brief.md"


def calling_identity(workspace: Path) -> HostIdentity:
    binding = claude_session.calling_binding(workspace)
    if binding.scope is None:
        raise claude_session.SessionError("Claude Code workspace transcript scope is unavailable")
    return HostIdentity("claude", binding.scope, binding.host_id)


def preview_steering(
    manager: SteeringManager,
    identity: HostIdentity,
    brief: ManagedBrief | None,
    *,
    previous: ManagedBrief | None = None,
) -> tuple[SteeringPreview, SteeringPreview]:
    if identity.provider != "claude":
        raise ValueError("Expected an exact Claude Code identity")
    guidance = {
        "scope": "Selected Claude Code workspace and its managed brief",
        "version_control_exposure": "CLAUDE.md and the managed brief can be tracked and shared.",
        "reload_instructions": "Resume the exact Claude Code session and verify the loaded guidance.",
    }
    import_directive = f"@{_BRIEF_PATH}"
    content = manager.preview(identity, _BRIEF_PATH, brief, previous=previous, **guidance)
    entry = manager.preview(
        identity,
        "CLAUDE.md",
        ManagedBrief(brief.revision, import_directive) if brief else None,
        previous=ManagedBrief(previous.revision, import_directive) if previous else None,
        **guidance,
    )
    # Install the target before its reference. Remove a reference before its target,
    # so an interrupted change cannot leave a managed reference to a missing file.
    return (content, entry) if brief else (entry, content)
