"""The connector programs an embedding app passes to the MACP core for built-in providers.

The core never names a connector module, so this helper lives with the connector. The child
starts with a minimal environment, so ``macp`` must be installed in the interpreter it runs.
"""

from __future__ import annotations

import sys
from pathlib import Path

from macpd.process import Command, ConnectorProgram

CONNECTOR_ID = "acp"


def builtin_connectors(python: Path | None = None) -> dict[str, ConnectorProgram]:
    """The ACP connector program by id, run as ``python -I -B -m macp_connector_acp``.

    ``python`` defaults to the running interpreter.
    """
    command = Command(python or Path(sys.executable), ("-I", "-B", "-m", "macp_connector_acp"))
    return {CONNECTOR_ID: ConnectorProgram(CONNECTOR_ID, command)}
