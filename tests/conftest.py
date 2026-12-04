"""Fixtures shared by session-manager and adapter conformance tests."""

import pytest


@pytest.fixture
def managed(tmp_path):
    from conformance.peers import managed_case

    with managed_case(tmp_path) as case:
        yield case
