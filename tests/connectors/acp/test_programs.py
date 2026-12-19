"""The built-in connector helper an embedding app passes to the core."""

import sys
from pathlib import Path

import macp_connector_acp
from macp_connector_acp import CONNECTOR_ID, builtin_connectors
from macpd.process import Command, ConnectorProgram


def test_builtin_connectors_run_the_acp_connector_module():
    assert CONNECTOR_ID == "acp"
    assert builtin_connectors() == {
        "acp": ConnectorProgram(
            "acp", Command(Path(sys.executable), ("-I", "-B", "-m", "macp_connector_acp"))
        )
    }
    assert set(macp_connector_acp.__all__) >= {"CONNECTOR_ID", "builtin_connectors"}


def test_builtin_connectors_take_another_interpreter():
    python = Path("/opt/example/bin/python3")
    (program,) = builtin_connectors(python).values()
    assert program.command.executable == python
    assert program.command.args == ("-I", "-B", "-m", "macp_connector_acp")
