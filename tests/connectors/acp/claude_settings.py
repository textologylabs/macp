"""Connector settings that reproduce the managed Claude ACP v1 adapter launch."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

_MANIFEST = Path(__file__).resolve().parents[3] / "providers" / "claude-code" / "provider.json"


def manifest_settings() -> dict[str, object]:
    """Return the connector settings in the built-in Claude Code provider manifest."""
    settings: dict[str, object] = json.loads(_MANIFEST.read_bytes())["connector"]["settings"]
    return settings


ADAPTER_VERSION = manifest_settings()["agentVersion"]["maximum"]


def claude_settings(
    node: Path, entry: Path, claude: Path, *, persist_session: bool = True
) -> dict[str, object]:
    """Return the manifest settings with absolute paths for the pinned adapter and CLI.

    Everything else, including the CLI version check (2.1.323 rejects stdin delivery of the
    SDK initialization fields, hence its minimum), comes from the manifest. The manifest names
    its programs by bare name for the core's recorded paths; this replaces them with absolute
    paths and lists them in ``requires`` so a test needs no recorded programs.
    """
    settings = deepcopy(manifest_settings())
    environment = settings["environment"]
    assert isinstance(environment, dict)
    session_meta = settings["sessionMeta"]
    assert isinstance(session_meta, dict)
    session_meta["claudeCode"]["options"]["persistSession"] = persist_session
    probe = settings["toolVersion"]
    assert isinstance(probe, dict)
    return {
        **settings,
        "command": [str(node), str(entry)],
        "requires": [
            {"name": "node", "path": str(node), "access": "execute"},
            {"name": "adapter", "path": str(entry), "access": "read"},
            {"name": "claude", "path": str(claude), "access": "execute"},
        ],
        "environment": {**environment, "CLAUDE_CODE_EXECUTABLE": str(claude)},
        "toolVersion": {**probe, "command": [str(claude), *probe["command"][1:]]},
    }
