"""Run the shared scenarios against the ACP connector process and a scripted ACP child."""

from __future__ import annotations

import asyncio

import pytest
from acp_peer import ScriptedAcpPeer
from conformance import scenarios
from conformance.peers import managed_case


@pytest.mark.parametrize("peer_type", [ScriptedAcpPeer], ids=["managed-acp"])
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


def test_peer_scratch_and_launches_come_from_the_connector(tmp_path):
    with managed_case(tmp_path, ScriptedAcpPeer) as case:

        async def run():
            try:
                session = await case.open()
                assert session["state"] == "ready"
                assert case.host.scratch(session["id"]).is_dir()
                # S17 checks these command lines, so the connector's launches must reach them.
                assert any(str(case.host.entry) in launch for launch in case.host.launches)
            finally:
                await case.peer.close()

        asyncio.run(run())
