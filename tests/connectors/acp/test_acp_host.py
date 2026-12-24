"""The ACP connector driven through the real process host, against a fake ACP agent."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from acp_fake import NATIVE_ID
from conformance.connectors import ManagedTestHost, fake_package

from macp_connector_acp import builtin_connectors
from macpd import registry
from macpd.api import bootstrap_workspace, start_service
from macpd.process import ProcessLimits
from macpd.registry import manifests
from macpd.registry import programs as program_records
from macpd.sessions.providers import ProviderSessions
from macpd.sessions.runtime import SessionConfig
from macpd.store.kernel import Store

_ROOT = Path(__file__).resolve().parents[3]
_PROVIDER = "example-acp"
_KEY = f"connector:{_PROVIDER}:acp"
_ENVIRONMENT = {"HOME", "USER", "LOGNAME", "PATH", "TMPDIR"}
_QUICK = {"request_timeout": 10.0, "initialize_timeout": 10.0, "shutdown_timeout": 5.0}
_OFFER = {
    "supported": [{"major": 3, "minMinor": 1, "maxMinor": 1}],
    "capabilities": ["agent-sessions"],
}


class _Client(http.client.HTTPConnection):
    """A client of the service's local socket."""

    def __init__(self, path, token):
        super().__init__("macpd-local", timeout=10)
        self.socket_path = str(path)
        self.token = token
        self.session = None

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)

    def call(self, method, path, payload=None):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json; charset=utf-8",
            **({"MACP-Session": self.session} if self.session else {}),
        }
        body = None if payload is None else json.dumps(payload).encode()
        self.request(method, path, body, headers)
        response = self.getresponse()
        return response.status, json.loads(response.read())


def _package(root):
    """A provider package whose manifest runs a copy of the fake ACP agent."""
    entry = root / "generic-agent.py"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    return fake_package(
        root / "providers",
        name=_PROVIDER,
        id=_PROVIDER,
        connector={"id": "acp", "settings": {"command": [sys.executable, str(entry)]}},
    )


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_the_process_host_runs_a_session_through_the_acp_connector(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    package = _package(tmp_path)
    spec = {
        "id": "ses_" + "0" * 32,
        "name": "Generic ACP",
        "folder": workspace,
        "profile": "neutral",
        "permissions": "ask",
        "model": None,
        "brief": None,
        "conversation": None,
    }

    async def exercise():
        host = ManagedTestHost(tmp_path)
        providers = ProviderSessions(
            host,
            builtin_connectors(),
            release=host.release,
            packages=(package,),
            limits=ProcessLimits(**_QUICK),
        )
        try:
            client = providers.client(spec, _PROVIDER)
            check = await client.check()
            assert check["state"] == "ready", check
            assert await client.open(spec) == {"native_id": NATIVE_ID, "state": "ready"}
            session = {
                "spec": spec,
                "kind": "managed",
                "native_id": NATIVE_ID,
                "state": "ready",
                "tool_version": None,
                "has_completed_turn": False,
            }
            events = []

            async def sink(event):
                events.append(event)

            delivery = {
                "id": "delivery",
                "frame": {"allowed": ["answer"]},
                "prompt": "ready",
                "expires_at": host.now() + timedelta(minutes=4),
            }
            await client.deliver(session, delivery, sink)
            for _ in range(1000):
                if any(event["kind"] == "ended" for event in events):
                    break
                await asyncio.sleep(0.01)
            assert [event["block"] for event in events if event["kind"] == "text"] == ["READY"]
            assert events[-1]["kind"] == "ended" and events[-1]["outcome"] == "completed"
            await client.close(session)
            processes = providers._providers[_PROVIDER].processes
            (program,) = processes.programs.values()
            assert program.key == _KEY
            assert "session" in program.interfaces
            assert "modes" in program.capabilities
            connector = [launch for launch in host.launches if launch[0] == _KEY]
            assert [launch[1:3] for launch in connector] == [
                (Path(sys.executable), ("-I", "-B", "-m", "macp_connector_acp"))
            ]
            assert set(connector[0][4]) == _ENVIRONMENT
            await providers.close()
            assert processes.programs == {}
            assert not _alive(program.pid)
        finally:
            await providers.close()
            await host.close()

    asyncio.run(asyncio.wait_for(exercise(), 30))


def test_a_recorded_program_starts_the_agent_and_its_loss_is_not_installed(tmp_path):
    root = tmp_path.resolve()
    entry = root / "generic-agent.py"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    wrapper = root / "bin" / "example-agent"
    wrapper.parent.mkdir(mode=0o700)
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{entry}" "$@"\n')
    wrapper.chmod(0o700)
    package = fake_package(
        root / "providers",
        name=_PROVIDER,
        id=_PROVIDER,
        connector={"id": "acp", "settings": {"command": ["example-agent"]}},
        requires={"programs": ["example-agent"]},
    )
    manifest = registry.inspect_manifest(package)
    store = Store(bootstrap_workspace(root / "workspace"), None)
    folder = root / "folder"
    folder.mkdir()
    spec = {
        "id": "ses_" + "1" * 32,
        "name": "Generic ACP",
        "folder": folder,
        "profile": "neutral",
        "permissions": "ask",
        "model": None,
        "brief": None,
        "conversation": None,
    }

    async def check():
        host = ManagedTestHost(root)
        providers = ProviderSessions(
            host,
            builtin_connectors(),
            release=host.release,
            packages=(package,),
            limits=ProcessLimits(**_QUICK),
            programs=lambda found: registry.recorded_programs(store, found),
        )
        try:
            client = providers.client(spec, _PROVIDER)
            result = await client.check()
            # The connector starts the agent itself, so an answered open shows the wrapper ran.
            opened = await client.open(spec) if result["state"] == "ready" else None
            return result, opened
        finally:
            await providers.close()
            await host.close()

    with closing(store.database):
        registry.record_programs(store, manifest, {"example-agent": wrapper})
        ready, opened = asyncio.run(asyncio.wait_for(check(), 30))
        assert (ready["state"], tuple(ready["missing"])) == ("ready", ())
        assert opened == {"native_id": NATIVE_ID, "state": "ready"}
        wrapper.unlink()
        blocked, opened = asyncio.run(asyncio.wait_for(check(), 30))
    assert (blocked["state"], blocked["reason"]) == ("blocked", "not-installed")
    assert tuple(blocked["missing"]) == ("example-agent",)
    assert opened is None


@pytest.fixture
def service_root():
    with tempfile.TemporaryDirectory(prefix=".sr-", dir=_ROOT) as temporary:
        root = Path(temporary)
        assert len(os.fsencode(root / "macpd.sock")) <= 103
        yield root


def test_session_start_runs_the_acp_connector_through_the_service(service_root):
    workspace = bootstrap_workspace(service_root)
    folder = service_root / "project"
    folder.mkdir()
    config = SessionConfig(
        service_root / "scratch",
        connectors=builtin_connectors(),
        providers=(_package(service_root),),
        tick_seconds=1,
        limits=ProcessLimits(**_QUICK),
    )
    request = {
        "connector": _PROVIDER,
        "adapter": "start",
        "name": "ACP agent",
        "folder": str(folder),
        "profile": "neutral",
        "permissions": "ask",
        "idempotencyKey": "acp-start",
    }
    with start_service(workspace, sessions=config) as service:
        with closing(_Client(service.socket_path, workspace.human.token)) as client:
            status, negotiated = client.call("POST", "/v3/sessions", _OFFER)
            assert status == 200, negotiated
            client.session = negotiated["sessionId"]
            status, created = client.call("POST", "/v3/sessions", request)
            assert status == 201, created
            assert (created["state"], created["nativeId"]) == ("ready", NATIVE_ID)


@pytest.mark.parametrize("change", ["renumbered", "rewritten", "swapped"])
def test_a_session_restores_after_a_renumbered_volume_but_not_a_swapped_program(
    service_root, monkeypatch, change
):
    root = service_root
    entry = root / "generic-agent.py"
    shutil.copyfile(Path(__file__).with_name("acp_fake.py"), entry)
    wrapper = root / "bin" / "example-agent"
    wrapper.parent.mkdir(mode=0o700)
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{entry}" "$@"\n')
    wrapper.chmod(0o700)
    package = fake_package(
        root / "providers",
        name=_PROVIDER,
        id=_PROVIDER,
        connector={"id": "acp", "settings": {"command": ["example-agent"]}},
        requires={"programs": ["example-agent"]},
    )
    workspace = bootstrap_workspace(root)
    store = Store(workspace, None)
    with closing(store.database):
        manifest = registry.inspect_manifest(package)
        if change == "rewritten":
            # Detected in a trusted tool folder, as an owner listing records it.
            monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: (wrapper.parent,))
            with store.condition:
                program_records.refresh_programs(store, [manifest], (wrapper.parent,), None)
        else:
            # An explicit install outside the trusted tool folders.
            monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: ())
            registry.record_programs(store, manifest, {"example-agent": wrapper})
    folder = root / "project"
    folder.mkdir()
    config = SessionConfig(
        root / "scratch",
        connectors=builtin_connectors(),
        providers=(package,),
        tick_seconds=1,
        limits=ProcessLimits(**_QUICK),
    )
    request = {
        "connector": _PROVIDER,
        "adapter": "start",
        "name": "ACP agent",
        "folder": str(folder),
        "profile": "neutral",
        "permissions": "ask",
        "idempotencyKey": "acp-restore",
    }

    def session(service):
        with closing(_Client(service.socket_path, workspace.human.token)) as client:
            status, negotiated = client.call("POST", "/v3/sessions", _OFFER)
            assert status == 200, negotiated
            client.session = negotiated["sessionId"]
            status, listed = client.call("GET", "/v3/sessions")
            assert status == 200, listed
            (found,) = listed["sessions"]
            return found

    with start_service(workspace, sessions=config) as service:
        with closing(_Client(service.socket_path, workspace.human.token)) as client:
            status, negotiated = client.call("POST", "/v3/sessions", _OFFER)
            assert status == 200, negotiated
            client.session = negotiated["sessionId"]
            status, created = client.call("POST", "/v3/sessions", request)
            assert status == 201, created
            assert created["state"] == "ready"

    def record():
        store = Store(workspace, None)
        with closing(store.database), store.condition:
            (row,) = store.rows("SELECT path, identity, origin FROM provider_programs")
        return row["path"], row["identity"], row["origin"]

    info = wrapper.stat()
    store = Store(workspace, None)
    with closing(store.database):
        if change == "renumbered":
            # A record from before this version, after a restart gave the volume a new number.
            with store.condition, store.write():
                store.run(
                    "UPDATE provider_programs SET identity = ?",
                    f"{info.st_dev + 1}:{info.st_ino}",
                )
        else:
            # Another program in place of the recorded one, which still passes every check:
            # an update in place, or a swap.
            with wrapper.open("a") as file:
                file.write("# replaced\n")
    before = record()
    with start_service(workspace, sessions=config) as service:
        restored = session(service)
    if change == "renumbered":
        assert restored["state"] == "ready", restored
        # Re-recorded on first use with the identity that survives a restart.
        assert record() == (str(wrapper), program_records.check_program(wrapper)[0], "installed")
    elif change == "rewritten":
        # Detection finds the same program again, so it is re-recorded and the session restores.
        assert restored["state"] == "ready", restored
        assert before[1] != program_records.check_program(wrapper)[0]
        assert record() == (str(wrapper), program_records.check_program(wrapper)[0], "detected")
    else:
        # Detection does not find it, so the changed record stays and nothing is re-recorded.
        assert record() == before
        assert (restored["state"], restored["reason"]) == ("blocked", "program-changed")
        assert "changed since it was recorded" in restored["detail"]
        assert "installed" not in restored["detail"]
