"""Connector settings that reproduce the managed Claude ACP v1 adapter launch."""

from __future__ import annotations

from pathlib import Path

ADAPTER_VERSION = "0.109.0"
_VERSION = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}"
_NATIVE_ID = r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_PAID_PLAN = r"(?i)(?:claude[ _-])?(?:pro|max|ultra|team|enterprise)"


def claude_settings(
    node: Path, entry: Path, claude: Path, *, persist_session: bool = True
) -> dict[str, object]:
    """Return the camelCase connector settings for the pinned adapter and CLI."""
    return {
        "command": [str(node), str(entry)],
        "requires": [
            {"name": "node", "path": str(node), "access": "execute"},
            {"name": "adapter", "path": str(entry), "access": "read"},
            {"name": "claude", "path": str(claude), "access": "execute"},
        ],
        "environment": {
            "CLAUDE_CODE_TMPDIR": "{scratch}",
            "CLAUDE_CODE_EXECUTABLE": str(claude),
            "CLAUDE_AGENT_ACP_PROTOCOL": "v1",
        },
        "toolVersion": {
            "command": [str(claude), "--version"],
            "pattern": f"({_VERSION})(?: \\(Claude Code\\))?\\s*",
            # 2.1.323 rejects stdin delivery of the SDK initialization fields.
            "minimum": "2.1.324",
            "environment": {"CLAUDE_CODE_TMPDIR": "{scratch}"},
        },
        "agentVersion": ADAPTER_VERSION,
        "clientCapabilities": {"auth": {"status": {}}},
        "auth": {
            "method": "auth/status",
            "statusUpdate": "auth/status_update",
            "kindUpdate": "_auth/status_update",
            "metaKey": "claudeCode",
            "acceptedKind": "account",
            "acceptedPlans": _PAID_PLAN,
            "mismatchKinds": ["gateway", "api_key", "external"],
            "login": "Claude subscription",
            "signInDetail": "Sign in to a paid Claude subscription in Claude Code.",
            "mismatchDetail": (
                "Claude Code reported a credential other than a paid Claude subscription."
            ),
        },
        # SDK-provisioned stdio servers originate from the session/new descriptor.
        "toolMeta": {"key": "claudeCode", "serverSource": "dynamic"},
        "sessionMeta": {
            "claudeCode": {
                "options": {
                    "settingSources": [],
                    "strictMcpConfig": True,
                    "settings": {"disableAllHooks": True},
                    "persistSession": persist_session,
                    "allowDangerouslySkipPermissions": False,
                    # MCP credentials belong in SDK initialization, never in argv.
                    "mcpServersDelivery": "initialize",
                    "settingsDelivery": "initialize",
                    "promptSuggestions": False,
                },
            },
        },
        "configOptions": [{"configId": "mode", "value": "default"}],
        "initialMode": "default",
        "nativeIdPattern": _NATIVE_ID,
        "serviceTool": "mcp__macp__start_guide",
        "actions": {
            "Bash": {"action": "command", "command": "command", "cwd": "cwd"},
            "Write": {"action": "edit", "path": "file_path", "strings": ["content"]},
            "Edit": {
                "action": "edit",
                "path": "file_path",
                "strings": ["old_string", "new_string"],
                "flags": ["replace_all"],
            },
        },
        "usageSource": "claude-agent-acp",
        "label": "Claude ACP",
        "tool": "Claude Code",
    }
