"""The connector's own process host for the ACP children it launches.

The core hands the connector its scratch folder as TMPDIR. ManagedHost then keeps
a private 0700 folder per session beneath it and reaps every child's process group
through its watchdog. The agent-operations descriptor arrives with session/open and
session/recover only, so an in-connector reload, such as a delivery that has to
reconnect a lost ACP child, reuses the descriptor last remembered for that session.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from macpd.sessions.adapter import StdioServer
from macpd.sessions.host import ManagedHost

SESSIONS = "macp-acp-sessions"


def scratch_root() -> Path:
    """Return the root for session folders inside the core-provided TMPDIR."""
    return Path(tempfile.gettempdir()) / SESSIONS


class ConnectorHost(ManagedHost):
    """A ManagedHost whose agent-operations descriptors come from the core's requests."""

    def __init__(self, root: Path) -> None:
        self._agent_ops: dict[str, StdioServer] = {}
        super().__init__(root, self._remembered, self._keep)

    def _remembered(self, session_id: str) -> StdioServer:
        try:
            return self._agent_ops[session_id]
        except KeyError:
            raise RuntimeError("No agent-operations server is known for this session") from None

    @staticmethod
    def _keep(_session_id: str) -> None:
        # The core owns the credential and revokes it. The connector only forgets it.
        return None

    def remember_agent_ops(self, session_id: str, descriptor: StdioServer) -> None:
        self._agent_ops[session_id] = descriptor

    def forget_agent_ops(self, session_id: str) -> None:
        self._agent_ops.pop(session_id, None)
