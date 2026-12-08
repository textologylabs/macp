"""Session start and the provider listing over the real socket, served by connector programs."""

from __future__ import annotations

import os
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from conformance.connectors import fake_package, fake_program
from test_kernel import Client
from test_ledger_routes import _OFFER, _valid

from macpd.api import bootstrap_workspace, start_service
from macpd.sessions.runtime import SessionConfig

_ROOT = Path(__file__).resolve().parents[2]
_START = "/v3/sessions"


@pytest.fixture
def workspace():
    with tempfile.TemporaryDirectory(prefix=".sr-", dir=_ROOT) as temporary:
        root = Path(temporary)
        assert len(os.fsencode(root / "macpd.sock")) <= 103
        yield bootstrap_workspace(root)


@pytest.fixture
def config(workspace):
    control = workspace.path / "control"
    control.mkdir()
    packages = workspace.path / "providers"
    providers = (
        fake_package(packages, control=control),
        fake_package(
            packages,
            name="example-other",
            id="example-other",
            connector={"id": "acp", "settings": {}},
        ),
    )
    return SessionConfig(
        workspace.path / "scratch",
        connectors={"fake": fake_program()},
        providers=providers,
        tick_seconds=1,
    )


def _request(folder, connector, key):
    return {
        "connector": connector,
        "adapter": "start",
        "name": "Provider agent",
        "folder": str(folder),
        "profile": "neutral",
        "permissions": "ask",
        "idempotencyKey": key,
    }


def test_session_start_serves_runnable_registry_providers(workspace, config):
    folder = workspace.path / "project"
    folder.mkdir()
    with start_service(workspace, sessions=config) as service:
        with closing(Client(service.socket_path, workspace.human.token)) as client:
            client.negotiate(_OFFER)
            status, listing = client.call("GET", "/v3/connectors")
            assert status == 200, listing
            assert {
                entry["id"]: entry["adapters"][0]["reason"] for entry in listing["connectors"]
            } == {"example-agent": "unsupported", "example-other": "later-version"}
            assert client.call("POST", "/v3/connectors/example-other/notice", {}) == (
                200,
                {"acknowledged": True},
            )
            assert client.call("POST", "/v3/connectors/macp.claude-code/notice", {})[0] == 404
            for connector in ("example-other", "macp.claude-code"):
                status, payload = client.call(
                    "POST", _START, _request(folder, connector, f"start-{connector}")
                )
                assert status == 409, payload
                assert payload["error"]["code"] == "unsupported_capability"
            status, created = client.call(
                "POST", _START, _request(folder, "example-agent", "start-agent")
            )
            assert status == 201, created
            _valid("session", created)
            assert created["state"] == "ready"
        store = service._store
        with store.condition:
            row = store.row("SELECT connector FROM sessions WHERE id = ?", created["id"])
        assert row["connector"] == "example-agent"

        async def programs(manager):
            providers = manager._provider.__self__
            return sorted(providers._providers["example-agent"].processes.programs)

        assert service._server.sessions.call(programs) == ["connector:example-agent:fake"]
