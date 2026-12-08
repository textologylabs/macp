"""Connector settings that reproduce the managed Claude ACP v1 adapter launch."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

_MANIFEST = Path(__file__).resolve().parents[3] / "providers" / "claude-code" / "provider.json"
_VERSION = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}"


def manifest_settings() -> dict[str, object]:
    """Return the connector settings in the built-in Claude Code provider manifest."""
    settings: dict[str, object] = json.loads(_MANIFEST.read_bytes())["connector"]["settings"]
    return settings


ADAPTER_VERSION = manifest_settings()["agentVersion"]


def claude_settings(
    node: Path, entry: Path, claude: Path, *, persist_session: bool = True
) -> dict[str, object]:
    """Return the manifest settings with the installation paths of the pinned adapter and CLI.

    The safety settings come from the manifest. Only the members that name an
    installed file are added here.
    """
    settings = deepcopy(manifest_settings())
    environment = settings["environment"]
    assert isinstance(environment, dict)
    session_meta = settings["sessionMeta"]
    assert isinstance(session_meta, dict)
    session_meta["claudeCode"]["options"]["persistSession"] = persist_session
    return {
        **settings,
        "command": [str(node), str(entry)],
        "requires": [
            {"name": "node", "path": str(node), "access": "execute"},
            {"name": "adapter", "path": str(entry), "access": "read"},
            {"name": "claude", "path": str(claude), "access": "execute"},
        ],
        "environment": {**environment, "CLAUDE_CODE_EXECUTABLE": str(claude)},
        "toolVersion": {
            "command": [str(claude), "--version"],
            "pattern": f"({_VERSION})(?: \\(Claude Code\\))?\\s*",
            # 2.1.323 rejects stdin delivery of the SDK initialization fields.
            "minimum": "2.1.324",
            "environment": {"CLAUDE_CODE_TMPDIR": "{scratch}"},
        },
    }
