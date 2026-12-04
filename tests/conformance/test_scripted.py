"""Run the shared scenarios against the opt-in scripted adapter."""

from __future__ import annotations

import asyncio

import pytest

from . import scenarios
from .peers import ScriptedManagedPeer, managed_case


@pytest.mark.parametrize("peer_type", [ScriptedManagedPeer], ids=["managed-fake"])
@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda scenario: scenario.__name__)
def test_scripted_conformance(tmp_path, peer_type, scenario):
    with managed_case(tmp_path, peer_type) as case:
        asyncio.run(scenario(case))
