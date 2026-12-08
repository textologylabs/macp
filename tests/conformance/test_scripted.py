"""Run the shared scenarios against the scripted adapters."""

from __future__ import annotations

import asyncio

import pytest

from . import scenarios
from .acp_peer import ScriptedAcpPeer
from .connector_peer import ConnectorFakePeer
from .peers import ScriptedManagedPeer, managed_case


@pytest.mark.parametrize(
    "peer_type",
    [ScriptedManagedPeer, ScriptedAcpPeer, ConnectorFakePeer],
    ids=["managed-fake", "managed-acp", "managed-fake-connector"],
)
@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda scenario: scenario.__name__)
def test_scripted_conformance(tmp_path, peer_type, scenario):
    with managed_case(tmp_path, peer_type) as case:

        async def run():
            try:
                await scenario(case)
            finally:
                if hasattr(case.peer, "close"):
                    await case.peer.close()

        asyncio.run(run())
