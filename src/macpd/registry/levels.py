"""Permission levels: the owner-facing choice of how much a session may do without asking.

A provider pack declares its levels in ``permissionLevels``. A level's native mapping, such
as an agent session mode, is connector-specific and lives in the connector settings, which
the core never reads. The core itself only approves the permission request kinds a level
names in ``approves``.
"""

from __future__ import annotations

from macpd.store.kernel import Object

# The levels of a pack that declares none.
FALLBACK_LEVELS: tuple[Object, ...] = (
    {
        "id": "ask",
        "label": "Ask",
        "description": "The agent asks before it runs a command or edits a file.",
        "approves": [],
        "changeable": True,
        "runsCommandsWithoutAsking": False,
    },
    {
        "id": "allow-edits",
        "label": "Allow edits",
        "description": "MACP approves safe edits inside the session folder. "
        "The agent asks before anything else.",
        "approves": ["edit"],
        "changeable": True,
        "runsCommandsWithoutAsking": False,
    },
)
# The level fields a listing shows.
PUBLIC_FIELDS = ("id", "label", "description", "changeable", "runsCommandsWithoutAsking")


def permission_levels(manifest: Object | None) -> tuple[Object, ...]:
    """The levels a provider offers, in display order: its own or the fallback levels.

    An unknown provider offers none.
    """
    if manifest is None:
        return ()
    declared = manifest.get("permissionLevels")
    return FALLBACK_LEVELS if declared is None else tuple(declared)


def permission_level(manifest: Object | None, level_id: str) -> Object | None:
    """One level the provider offers, or None when it does not offer that id."""
    return next((level for level in permission_levels(manifest) if level["id"] == level_id), None)


def approves(manifest: Object | None, level_id: str) -> frozenset[str]:
    """The permission request kinds MACP approves at a level; none for an undeclared level."""
    level = permission_level(manifest, level_id)
    return frozenset() if level is None else frozenset(level["approves"])


def public_level(level: Object) -> Object:
    """A level as the listing shows it."""
    return {field: level[field] for field in PUBLIC_FIELDS}
