"""Revocable, service-local credentials for managed MCP children."""

from __future__ import annotations

import hashlib
import re
import secrets
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from zipimport import zipimporter

import macpd

if TYPE_CHECKING:
    from macpd.sessions.adapter import StdioServer

TOKEN_ENV = "MACPD_AGENT_OPS_TOKEN"
SOCKET_ENV = "MACPD_AGENT_OPS_SOCKET"
PATH = "/internal/agent-ops"
_TOKEN = re.compile(r"macpd-agent-[A-Za-z0-9_-]{43}")
_MODULE = "macpd.agentops.mcp"
_ARCHIVE_BOOTSTRAP = """\
import importlib.util
import runpy
import sys
from zipimport import zipimporter

archive, root = sys.argv[1:]
module = "macpd.agentops.mcp"
sys.path.insert(0, root)
try:
    spec = importlib.util.find_spec(module)
except ModuleNotFoundError:
    raise SystemExit(1) from None
if spec is None or not isinstance(spec.loader, zipimporter) or spec.loader.archive != archive:
    raise SystemExit(1)
sys.argv = [module]
runpy.run_module(module, run_name="__main__", alter_sys=True)
"""


class SessionCredentials:
    """Store only digests. Call under the owning store's condition."""

    def __init__(self) -> None:
        self._by_session: dict[str, bytes] = {}
        self._by_digest: dict[bytes, str] = {}

    def descriptor(self, session: str, socket_path: Path) -> StdioServer:
        """Rotate the binding and supply its authority only in the child environment."""
        args = _child_arguments()
        token = f"macpd-agent-{secrets.token_urlsafe(32)}"
        digest = _digest(token)
        self.revoke(session)
        self._by_session[session] = digest
        self._by_digest[digest] = session
        return {
            "name": "macp",
            "command": Path(sys.executable),
            "args": args,
            "env": {TOKEN_ENV: token, SOCKET_ENV: str(socket_path)},
        }

    def revoke(self, session: str) -> None:
        digest = self._by_session.pop(session, None)
        if digest is not None:
            del self._by_digest[digest]

    def resolve(self, token: str) -> str | None:
        if not _TOKEN.fullmatch(token):
            return None
        return self._by_digest.get(_digest(token))


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def _child_arguments() -> tuple[str, ...]:
    loader = macpd.__loader__
    if not isinstance(loader, zipimporter):
        return ("-I", "-B", "-m", _MODULE)
    archive = Path(loader.archive).resolve(strict=True)
    root = archive / loader.prefix
    return ("-I", "-S", "-B", "-c", _ARCHIVE_BOOTSTRAP, str(archive), str(root))
