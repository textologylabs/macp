"""Connector manifest safety, passive discovery and authenticated notice recording."""

import json
import os
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from test_kernel import Client

from macpd.api import bootstrap_workspace, start_service
from macpd.connectors import discover, discovery, inspect_manifest

_ROOT = Path(__file__).resolve().parents[2]
_CONTRACTS = _ROOT / "contracts" / "v3" / "schemas"
_CLAUDE = "macp.claude-code"
_NOTICE = f"/v3/connectors/{_CLAUDE}/notice"
_FEATURE = {
    "supported": [{"major": 3, "minMinor": 1, "maxMinor": 1}],
    "capabilities": ["agent-sessions"],
}


def _fixture(connector=_CLAUDE):
    return json.loads((_ROOT / "connectors" / connector / "connector.json").read_bytes())


def _schema(name):
    return Draft202012Validator(
        json.loads((_CONTRACTS / f"{name}.json").read_bytes()), format_checker=FormatChecker()
    )


def _package(parent, name, manifest):
    package = parent / name
    package.mkdir()
    (package / "connector.json").write_text(json.dumps(manifest))
    return package


def test_builtin_connector_projection_matches_contract():
    connectors = discover(tool_dirs=())
    assert [entry["id"] for entry in connectors] == [_CLAUDE, "macp.codex", "macp.kiro"]
    for entry in connectors:
        manifest = _fixture(entry["id"])
        _schema("connector-manifest").validate(manifest)
        for key in ("id", "name", "publisher", "description", "icon"):
            assert entry[key] == manifest[key]
        assert entry["notice"] == {"text": manifest["notice"], "acknowledged": False}
        assert entry["requirement"] == {"state": "not-installed", "action": manifest["setup"][0]}
        assert len(entry["adapters"]) == len(manifest["adapters"])
        for published, adapter in zip(entry["adapters"], manifest["adapters"], strict=True):
            for key in ("id", "kind", "label"):
                assert published[key] == adapter[key]
            assert published["available"] is False
            assert published["reason"] == (
                "not-installed" if entry["id"] == _CLAUDE else "later-version"
            )
            _schema("capabilities").validate(published["capabilities"])
            assert published["capabilities"]["values"] == {}


def test_discovery_only_checks_registered_absolute_locations(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    marker = tmp_path / "ran"
    binary.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert discover(tool_dirs=())[0]["requirement"]["state"] == "not-installed"
    found = discover(tool_dirs=(tmp_path,))[0]
    assert found["requirement"]["state"] == "unverified"
    assert found["adapters"][0]["available"] is False
    assert not marker.exists()
    assert discover(tool_dirs=(tmp_path,), drivers=frozenset())[0]["adapters"][0]["reason"] == (
        "later-version"
    )
    binary.unlink()
    binary.symlink_to("/usr/bin/true")
    assert discover(tool_dirs=(tmp_path,))[0]["requirement"]["state"] == "not-installed"
    with pytest.raises(ValueError, match="absolute"):
        discover(tool_dirs=(Path("."),))


def test_dock_lookup_recognizes_native_installer_links(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / ".local/bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setattr(discovery, "trusted_tool_dirs", lambda: (bin_dir,))
    targets = {
        "claude": tmp_path / ".local/share/claude/versions/2.0.0",
        "codex": tmp_path
        / ".codex/packages/standalone/releases/0.2.0-aarch64-apple-darwin/bin/codex",
        "kiro-cli": Path("/usr/bin/true"),
    }
    for binary, target in targets.items():
        if target.is_relative_to(tmp_path):
            target.parent.mkdir(parents=True)
            target.write_text("fixture only")
            target.chmod(0o700)
        (bin_dir / binary).symlink_to(target)
    assert [item["requirement"]["state"] for item in discover()] == [
        "unverified",
        "unverified",
        "not-installed",
    ]


@pytest.mark.parametrize("binary", ["sh", "bash", "/bin/claude", "../claude", "kiro-cli", "true"])
def test_bound_tool_names_cannot_be_substituted(tmp_path, binary):
    manifest = _fixture()
    manifest["requires"]["binary"] = binary
    package = _package(tmp_path, "connector", manifest)
    with pytest.raises(ValueError, match="Invalid connector manifest"):
        inspect_manifest(package)


def test_corrupt_missing_or_duplicate_candidates_leave_other_connectors_visible(tmp_path):
    claude = _package(tmp_path, "claude", _fixture())
    codex = _package(tmp_path, "codex", _fixture("macp.codex"))
    missing = tmp_path / "missing"
    bad = _package(tmp_path, "bad", _fixture("macp.kiro"))
    path = bad / "connector.json"
    path.write_text('{"id":"macp.kiro","id":"macp.codex"}')
    candidates = (claude, missing, bad, codex)
    assert [item["id"] for item in discover(candidates, tool_dirs=())] == [_CLAUDE, "macp.codex"]
    with pytest.raises(ValueError, match="Invalid connector manifest"):
        inspect_manifest(bad)
    path.write_bytes(b" " * (64 * 1024 + 1))
    with pytest.raises(ValueError, match="byte limit"):
        inspect_manifest(bad)
    path.unlink()
    path.symlink_to(claude / "connector.json")
    with pytest.raises(OSError):
        inspect_manifest(bad)
    assert [item["id"] for item in discover(candidates + (claude,), tool_dirs=())] == ["macp.codex"]


def test_unrecognised_extensions_do_not_control_launch_or_projection(tmp_path):
    manifest = _fixture()
    manifest["executable"] = "/usr/bin/true"
    manifest["adapters"][0]["launch"] = {"command": "/usr/bin/true"}
    manifest["adapters"][0]["declares"]["private.test"] = True
    package = _package(tmp_path, "connector", manifest)
    actual = discover((package,), tool_dirs=())[0]
    assert "executable" not in actual
    assert "launch" not in actual["adapters"][0]
    assert actual["adapters"][0]["capabilities"]["values"] == {}


def test_connector_routes_gate_feature_and_persist_one_notice_per_owner():
    with tempfile.TemporaryDirectory(prefix="c-", dir=_ROOT) as root:
        assert len(os.fsencode(Path(root) / "macpd.sock")) <= 103
        workspace = bootstrap_workspace(root)
        with start_service(workspace) as service:
            with (
                closing(Client(service.socket_path, workspace.human.token)) as owner,
                closing(Client(service.socket_path, workspace.agents[0].token)) as agent,
            ):
                assert owner.call("GET", "/v3/connectors")[0] == 401
                owner.negotiate()
                assert owner.call("GET", "/v3/connectors")[0] == 409
                assert owner.call("POST", _NOTICE, {})[0] == 409
                owner.negotiate(_FEATURE)
                agent.negotiate(_FEATURE)
                assert agent.call("POST", _NOTICE, {})[0] == 403
                assert owner.call("POST", "/v3/connectors/unknown/notice", {})[0] == 404
                assert owner.call("POST", _NOTICE, {"connector": "macp.codex"})[0] == 400
                status, response = owner.call("GET", "/v3/connectors")
                assert status == 200
                assert response["connectors"][0]["notice"]["acknowledged"] is False
                assert owner.call("POST", _NOTICE, {}) == (200, {"acknowledged": True})
                store = service._store
                with store.condition:
                    original = dict(store.row("SELECT * FROM connector_notices"))
                assert owner.call("POST", _NOTICE, {}) == (200, {"acknowledged": True})
                with store.condition:
                    assert [dict(row) for row in store.rows("SELECT * FROM connector_notices")] == [
                        original
                    ]
                assert original["owner"] == workspace.human.endpoint_id
                assert original["connector"] == _CLAUDE
                assert (
                    agent.call("GET", "/v3/connectors")[1]["connectors"][0]["notice"][
                        "acknowledged"
                    ]
                    is False
                )
        with start_service(workspace) as service:
            with closing(Client(service.socket_path, workspace.human.token)) as owner:
                owner.negotiate(_FEATURE)
                assert (
                    owner.call("GET", "/v3/connectors")[1]["connectors"][0]["notice"][
                        "acknowledged"
                    ]
                    is True
                )
