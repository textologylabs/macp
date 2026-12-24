"""Provider manifest safety, passive registry reads and authenticated notice recording."""

import base64
import grp
import json
import os
import pwd
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from test_kernel import Client

from macpd import registry
from macpd.api import bootstrap_workspace, start_service
from macpd.registry import discover, inspect_manifest, load, manifests
from macpd.registry import programs as program_records
from macpd.store.kernel import Principal, Store

_ROOT = Path(__file__).resolve().parents[2]
_PROVIDERS = _ROOT / "providers"
_CONTRACTS = _ROOT / "contracts" / "v3" / "schemas"
_CLAUDE = "macp.claude-code"
_NOTICE = f"/v3/connectors/{_CLAUDE}/notice"
_FEATURE = {
    "supported": [{"major": 3, "minMinor": 1, "maxMinor": 1}],
    "capabilities": ["agent-sessions"],
}
_BUILTIN = {"macp.claude-code": "claude-code", "macp.codex": "codex", "macp.kiro": "kiro"}


def _fixture(provider=_CLAUDE):
    return json.loads((_PROVIDERS / _BUILTIN[provider] / "provider.json").read_bytes())


def _general_steps(manifest):
    """The manifest with only its general setup steps, for fixtures that change its programs."""
    return {**manifest, "setup": [step for step in manifest["setup"] if "program" not in step]}


def _schema(name):
    return Draft202012Validator(
        json.loads((_CONTRACTS / f"{name}.json").read_bytes()), format_checker=FormatChecker()
    )


def _package(parent, name, manifest):
    package = parent / name
    package.mkdir()
    (package / "provider.json").write_text(json.dumps(manifest))
    return package


def test_builtin_providers_are_acp_manifests_only():
    assert sorted(path.name for path in _PROVIDERS.iterdir()) == sorted(_BUILTIN.values())
    for provider_id, folder in _BUILTIN.items():
        package = _PROVIDERS / folder
        assert [path.name for path in package.iterdir()] == ["provider.json"]
        manifest = _fixture(provider_id)
        _schema("provider-manifest").validate(manifest)
        assert inspect_manifest(package) == manifest
        assert manifest["id"] == provider_id
        assert "command" not in manifest
        assert manifest["connector"]["id"] == "acp"
        settings = manifest["connector"]["settings"]
        command = settings["command"]
        assert command and all(isinstance(item, str) and item for item in command)
        # Every program the settings start or pass on is declared, so the core records it.
        probe = settings.get("toolVersion", {})
        environments = [settings.get("environment", {}), probe.get("environment", {})]
        values = [
            *command[1:],
            *probe.get("command", [])[1:],
            *(value for environment in environments for value in environment.values()),
        ]
        referenced = {command[0], *probe.get("command", [])[:1]} | {
            value[len("{program:") : -1] for value in values if value.startswith("{program:")
        }
        assert referenced <= set(registry.program_names(manifest))
    labels = {provider_id: registry.label(_fixture(provider_id)) for provider_id in _BUILTIN}
    assert labels == {
        "macp.claude-code": "claude-code",
        "macp.codex": "codex",
        "macp.kiro": "kiro-cli",
    }


def test_builtin_packs_name_the_publisher_and_a_labelled_step_per_program():
    for provider_id in _BUILTIN:
        manifest = _fixture(provider_id)
        assert manifest["publisher"] == "Textology Labs"
        assert "ACP" not in manifest["description"]
        assert manifest["icon"] == "glyph:terminal" and "iconFile" not in manifest
        general, *steps = manifest["setup"]
        assert general["kind"] == "install" and "program" not in general
        assert [step["program"] for step in steps] == list(registry.program_names(manifest))
        for step in steps:
            assert step["kind"] == "install" and step["label"]
            assert step["url"].startswith("https://")


def test_builtin_packs_declare_their_permission_levels():
    levels = {
        provider_id: [level["id"] for level in registry.permission_levels(_fixture(provider_id))]
        for provider_id in _BUILTIN
    }
    assert levels == {
        "macp.claude-code": ["ask", "allow-edits", "auto", "bypass"],
        "macp.codex": ["read-only", "workspace", "auto", "full-access"],
        "macp.kiro": ["ask", "trust-all"],
    }
    # MACP cannot classify Codex edits yet, so Codex offers no level that approves them.
    assert registry.approves(_fixture("macp.codex"), "allow-edits") == frozenset()
    # The flag a client warns on, per level: only Ask keeps every command behind a question.
    runs_commands = {
        provider_id: {
            level["id"]: level["runsCommandsWithoutAsking"]
            for level in registry.permission_levels(_fixture(provider_id))
        }
        for provider_id in _BUILTIN
    }
    assert runs_commands == {
        "macp.claude-code": {"ask": False, "allow-edits": True, "auto": True, "bypass": True},
        "macp.codex": {"read-only": True, "workspace": True, "auto": True, "full-access": True},
        "macp.kiro": {"ask": False, "trust-all": True},
    }
    for provider_id in _BUILTIN:
        manifest = _fixture(provider_id)
        declared = {level["id"] for level in registry.permission_levels(manifest)}
        # Every native mapping names a declared level.
        assert set(manifest["connector"]["settings"].get("permissionLevels", {})) <= declared
        assert all(level["changeable"] for level in registry.permission_levels(manifest))
    claude = _fixture()
    assert all(not level["approves"] for level in claude["permissionLevels"])
    assert claude["connector"]["settings"]["permissionLevels"] == {
        "ask": {"mode": "default"},
        "allow-edits": {"mode": "acceptEdits"},
        "auto": {"mode": "auto"},
        "bypass": {"mode": "bypassPermissions"},
    }
    codex = _fixture("macp.codex")
    assert codex["connector"]["settings"]["permissionLevels"] == {
        "read-only": {"mode": "read-only"},
        "workspace": {"mode": "workspace-write"},
        "auto": {"mode": "agent"},
        "full-access": {"mode": "agent-full-access"},
    }
    options = claude["connector"]["settings"]["sessionMeta"]["claudeCode"]["options"]
    assert options["allowDangerouslySkipPermissions"] is True
    assert registry.approves(_fixture("macp.kiro"), "trust-all") == {"command", "edit", "other"}
    assert registry.approves(_fixture("macp.kiro"), "allow-edits") == frozenset()


def test_builtin_packs_declare_keepalive():
    policies = {
        provider_id: registry.keepalive_policy(_fixture(provider_id)) for provider_id in _BUILTIN
    }
    assert policies == {
        "macp.claude-code": {"intervalSeconds": 300, "onIdle": "away"},
        "macp.codex": {"intervalSeconds": 300, "onIdle": "away"},
        "macp.kiro": {"intervalSeconds": 300, "onIdle": "away"},
    }
    for provider_id in _BUILTIN:
        _schema("provider-manifest").validate(_fixture(provider_id))


def test_registry_reads_the_builtin_folder():
    # A source checkout reads the repository folder; an installed wheel reads its own copy.
    root = manifests.builtin_root()
    assert root is not None and root.name == "providers"
    assert sorted(
        path.name for path in root.iterdir() if path.is_dir() and path.name != "__pycache__"
    ) == sorted(_BUILTIN.values())
    assert list(load()) == [_CLAUDE, "macp.codex", "macp.kiro"]
    assert registry.provider("macp.kiro") == _fixture("macp.kiro")
    assert registry.provider("macp.unknown") is None


def test_builtin_provider_projection_matches_contract():
    providers = discover(tool_dirs=())
    assert [entry["id"] for entry in providers] == [_CLAUDE, "macp.codex", "macp.kiro"]
    for entry in providers:
        manifest = _fixture(entry["id"])
        for key in ("id", "name", "publisher", "description", "icon"):
            assert entry[key] == manifest[key]
        assert entry["notice"] == {"text": manifest["notice"], "acknowledged": False}
        assert entry["connector"] == "acp"
        assert "iconImage" not in entry
        assert [level["id"] for level in entry["permissionLevels"]] == [
            level["id"] for level in registry.permission_levels(manifest)
        ]
        (own,) = (
            {"kind": "install", "url": step["url"]}
            for step in manifest["setup"]
            if step.get("program") == manifest["requires"]["binary"]
        )
        assert entry["requirement"] == {"state": "not-found", "action": own}
        (published,) = entry["adapters"]
        assert (published["id"], published["kind"]) == ("start", "managed")
        assert published["available"] is False
        assert published["reason"] == "not-installed"
        _schema("capabilities").validate(published["capabilities"])
        assert published["capabilities"]["values"] == {}
    _schema("provider-listing").validate({"connectors": providers})


def _states(entries):
    _schema("provider-listing").validate({"connectors": entries})
    return [
        (entry["requirement"]["state"], entry["requirement"].get("missing")) for entry in entries
    ]


def test_discovery_only_checks_registered_absolute_locations(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    marker = tmp_path / "ran"
    binary.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert _states(discover(tool_dirs=()))[0] == ("not-found", None)
    # The agent tool is present, but its adapter and interpreter are not.
    found = discover(tool_dirs=(tmp_path,))[0]
    assert _states([found]) == [("needs-setup", ["claude-agent-acp", "node"])]
    assert found["requirement"]["action"]["kind"] == "install"
    assert (found["adapters"][0]["available"], found["adapters"][0]["reason"]) == (
        False,
        "not-installed",
    )
    for name in ("claude-agent-acp", "node"):
        _program(tmp_path, name)
    ready = discover(tool_dirs=(tmp_path,))[0]
    assert _states([ready]) == [("ready", None)]
    assert "action" not in ready["requirement"]
    # Being ready is a setup state; the start entry still has no version or sign-in proof.
    assert (ready["adapters"][0]["available"], ready["adapters"][0]["reason"]) == (
        False,
        "unsupported",
    )
    assert not marker.exists()
    later = discover(tool_dirs=(tmp_path,), connectors=frozenset())[0]
    assert _states([later]) == [("later-version", None)]
    assert later["adapters"][0]["reason"] == "later-version"
    assert discover(tool_dirs=(tmp_path,), connectors={"acp"})[0]["adapters"][0]["reason"] == (
        "unsupported"
    )
    # A link the core will not record leaves the tool present but unusable.
    binary.unlink()
    binary.symlink_to("/usr/bin/true")
    assert _states(discover(tool_dirs=(tmp_path,)))[0] == ("needs-setup", ["claude"])
    with pytest.raises(ValueError, match="absolute"):
        discover(tool_dirs=(Path("."),))


def test_the_binary_comes_from_the_manifest(tmp_path):
    manifest = _general_steps(_fixture())
    manifest["id"] = "example.tool"
    manifest["requires"] = {"binary": "example-tool"}
    package = _package(tmp_path, "example", manifest)
    tools = tmp_path / "bin"
    tools.mkdir()
    assert _states(discover((package,), tool_dirs=(tools,))) == [("not-found", None)]
    (tools / "example-tool").write_text("fixture only")
    (tools / "example-tool").chmod(0o700)
    assert _states(discover((package,), tool_dirs=(tools,))) == [("ready", None)]
    del manifest["requires"]["binary"]
    (package / "provider.json").write_text(json.dumps(manifest))
    (entry,) = discover((package,), tool_dirs=())
    assert _states([entry]) == [("ready", None)]
    assert entry["adapters"][0]["reason"] == "unsupported"


def test_dock_lookup_recognizes_native_installer_links(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / ".local/bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: (bin_dir,))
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
    # The native installs are found; each still needs its adapter and interpreter, and the
    # link to a system file is present but never recorded.
    assert _states(discover()) == [
        ("needs-setup", ["claude-agent-acp", "node"]),
        ("needs-setup", ["codex-acp", "node"]),
        ("needs-setup", ["kiro-cli"]),
    ]


@pytest.mark.parametrize("binary", ["sh", "bash", "/bin/claude", "../claude", "Claude"])
def test_bound_tool_names_cannot_be_substituted(tmp_path, binary):
    manifest = _fixture()
    manifest["requires"]["binary"] = binary
    package = _package(tmp_path, "provider", manifest)
    with pytest.raises(ValueError, match="Invalid provider manifest"):
        inspect_manifest(package)


def _tested(minimum, maximum, package="@agentclientprotocol/claude-agent-acp"):
    return {"package": package, "minimum": minimum, "maximum": maximum}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda manifest: manifest.pop("connector"), "Invalid provider manifest"),
        (lambda manifest: manifest.pop("version"), "Invalid provider manifest"),
        (lambda manifest: manifest["providerApi"].update(major=2), "Invalid provider manifest"),
        (lambda manifest: manifest["providerApi"].update(minMinor=1), "Unsupported provider API"),
        (lambda manifest: manifest.update(id="owner"), "Reserved provider identity"),
        (lambda manifest: manifest.update(processScope="turn"), "Invalid provider manifest"),
        (
            lambda manifest: manifest.update(command={"executable": "/usr/bin/true"}),
            "Invalid provider manifest",
        ),
        (
            lambda manifest: manifest["capabilities"].update(modes={"major": 1}),
            "Invalid provider manifest",
        ),
        (
            lambda manifest: manifest["capabilities"].update(Modes={"major": 1, "minor": 0}),
            "Invalid provider manifest",
        ),
        (
            lambda manifest: manifest.update(requires={"minVersion": "1.0.0"}),
            "Invalid provider manifest",
        ),
        (
            lambda manifest: manifest["setup"][0].update(url="https://user@example.com/"),
            "Invalid provider setup URL",
        ),
        (
            lambda manifest: manifest["setup"][1].pop("label"),
            "Invalid provider manifest",
        ),
        (lambda manifest: manifest.update(iconFile="icon.svg"), "Invalid provider manifest"),
        (
            lambda manifest: manifest["setup"][1].update(program="example-tool"),
            "Invalid provider setup step",
        ),
        (
            lambda manifest: manifest["setup"].append(dict(manifest["setup"][1])),
            "Invalid provider setup step",
        ),
        (
            lambda manifest: manifest.update(permissionLevels=[_level("ask"), _level("ask")]),
            "Invalid permission level",
        ),
        (
            # The schema requires a level that approves commands to say it runs them.
            lambda manifest: manifest.update(permissionLevels=[_level("run", ["command"])]),
            "Invalid provider manifest",
        ),
        (
            # The schema requires a level that approves commands to say it runs them.
            lambda manifest: manifest.update(permissionLevels=[_level("any", ["other"])]),
            "Invalid provider manifest",
        ),
        (
            lambda manifest: manifest.update(permissionLevels=[_level("Ask")]),
            "Invalid provider manifest",
        ),
        (
            lambda manifest: manifest.update(permissionLevels=[_level("ask", ["read"])]),
            "Invalid provider manifest",
        ),
        (lambda manifest: manifest.update(permissionLevels=[]), "Invalid provider manifest"),
        (
            lambda manifest: manifest["requires"]["versions"].update(
                {"example-tool": _tested("0.1.0", "0.2.0")}
            ),
            "Invalid program version range",
        ),
        (
            lambda manifest: manifest["requires"]["versions"].update(
                {"claude-agent-acp": _tested("0.110.0", "0.109.0")}
            ),
            "Invalid program version range",
        ),
        (
            lambda manifest: manifest["requires"]["versions"]["claude-agent-acp"].update(
                maximum="0.110.0-beta.1"
            ),
            "Invalid provider manifest",
        ),
    ],
)
def test_malformed_or_unsupported_manifests_are_rejected(tmp_path, change, message):
    manifest = _fixture()
    change(manifest)
    package = _package(tmp_path, "provider", manifest)
    with pytest.raises(ValueError, match=message):
        inspect_manifest(package)
    assert discover((package,), tool_dirs=()) == []


def test_optional_manifest_fields_are_accepted(tmp_path):
    manifest = _fixture()
    manifest["command"] = {"executable": "bin/provider", "args": ["--stdio"]}
    manifest["processScope"] = "session"
    manifest["capabilities"] = {**manifest["capabilities"], "modes": {"major": 1, "minor": 0}}
    del manifest["label"]
    _schema("provider-manifest").validate(manifest)
    package = _package(tmp_path, "provider", manifest)
    assert inspect_manifest(package) == manifest
    assert registry.label(manifest) == manifest["id"]


def test_a_sign_in_step_may_name_a_program_that_has_an_install_step(tmp_path):
    manifest = _fixture()
    manifest["setup"].append(
        {"kind": "sign-in", "url": "https://example.com/", "program": "claude", "label": "Claude"}
    )
    assert inspect_manifest(_package(tmp_path, "provider", manifest)) == manifest


def _level(level_id, approves=(), *, runs=False, changeable=True):
    return {
        "id": level_id,
        "label": level_id.title(),
        "description": f"The {level_id} level.",
        "approves": list(approves),
        "changeable": changeable,
        "runsCommandsWithoutAsking": runs,
    }


def test_a_pack_without_levels_offers_the_fallback_levels(tmp_path):
    manifest = _fixture("macp.codex")
    manifest.pop("permissionLevels", None)
    package = _package(tmp_path, "provider", manifest)
    assert registry.permission_levels(manifest) == registry.FALLBACK_LEVELS
    assert [level["id"] for level in registry.FALLBACK_LEVELS] == ["ask", "allow-edits"]
    assert registry.approves(manifest, "ask") == frozenset()
    assert registry.approves(manifest, "allow-edits") == {"edit"}
    assert registry.approves(manifest, "bypass") == frozenset()
    assert registry.permission_level(manifest, "bypass") is None
    assert registry.permission_levels(None) == ()
    assert registry.approves(None, "ask") == frozenset()
    (entry,) = discover((package,), tool_dirs=())
    assert entry["permissionLevels"] == [
        {key: value for key, value in level.items() if key != "approves"}
        for level in registry.FALLBACK_LEVELS
    ]
    _schema("provider-listing").validate({"connectors": [entry]})


def test_keepalive_policy_needs_the_capability(tmp_path):
    manifest = {key: value for key, value in _fixture("macp.codex").items() if key != "keepalive"}
    manifest["capabilities"] = {}
    assert registry.keepalive_policy(manifest) is None
    assert registry.keepalive_policy(None) is None
    policy = {"intervalSeconds": 60, "onIdle": "reload"}
    manifest["capabilities"] = {"keepalive": {"major": 1, "minor": 0}}
    manifest["keepalive"] = policy
    assert inspect_manifest(_package(tmp_path, "provider", manifest)) == manifest
    assert registry.keepalive_policy(manifest) == policy
    # The block and the capability need each other.
    without_capability = {**manifest, "capabilities": {}}
    without_policy = {key: value for key, value in manifest.items() if key != "keepalive"}
    for index, invalid in enumerate((without_capability, without_policy)):
        with pytest.raises(ValueError, match="Invalid provider manifest"):
            inspect_manifest(_package(tmp_path, f"invalid-{index}", invalid))


def test_declared_levels_are_listed_without_their_approvals(tmp_path):
    manifest = _fixture("macp.codex")
    levels = [_level("ask"), _level("trust-all", ["command", "edit", "other"], runs=True)]
    manifest["permissionLevels"] = levels
    _schema("provider-manifest").validate(manifest)
    package = _package(tmp_path, "provider", manifest)
    assert inspect_manifest(package) == manifest
    assert registry.permission_levels(manifest) == tuple(levels)
    assert registry.approves(manifest, "trust-all") == {"command", "edit", "other"}
    (entry,) = discover((package,), tool_dirs=())
    assert entry["permissionLevels"] == [
        {key: value for key, value in level.items() if key != "approves"} for level in levels
    ]
    _schema("provider-listing").validate({"connectors": [entry]})


def _png(width=32, height=32, size=64):
    header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
    header += width.to_bytes(4, "big") + height.to_bytes(4, "big")
    return header + b"\x00" * (size - len(header))


def _icon_entry(tmp_path, write):
    manifest = {**_fixture(), "iconFile": "icon.png"}
    package = _package(tmp_path, "provider", manifest)
    write(package / "icon.png")
    (entry,) = discover((package,), tool_dirs=())
    _schema("provider-listing").validate({"connectors": [entry]})
    assert entry["icon"] == "glyph:terminal"
    return entry


def test_a_valid_png_icon_is_embedded_in_the_listing(tmp_path):
    raw = _png(size=16 * 1024)
    entry = _icon_entry(tmp_path, lambda path: path.write_bytes(raw))
    assert entry["iconImage"] == "data:image/png;base64," + base64.b64encode(raw).decode()


@pytest.mark.parametrize(
    "write",
    [
        lambda path: None,
        lambda path: path.write_bytes(_png(size=16 * 1024 + 1)),
        lambda path: path.write_bytes(b"<svg/>" + _png()[6:]),
        lambda path: path.write_bytes(_png()[:20]),
        lambda path: path.write_bytes(_png(width=257)),
        lambda path: path.write_bytes(_png(height=0)),
        lambda path: path.write_bytes(_png().replace(b"IHDR", b"IDAT")),
        lambda path: path.mkdir(),
        lambda path: os.mkfifo(path),
        lambda path: (path.parent / "real.png").write_bytes(_png()) and path.symlink_to("real.png"),
    ],
    ids=[
        "missing",
        "oversized",
        "not-png",
        "short",
        "too-wide",
        "zero-height",
        "no-header",
        "folder",
        "fifo",
        "symlink",
    ],
)
def test_an_unusable_icon_leaves_the_provider_listed_without_an_image(tmp_path, write):
    assert "iconImage" not in _icon_entry(tmp_path, write)


def test_setup_steps_name_each_missing_program_and_its_own_install_page(tmp_path):
    manifest = _fixture()
    general, claude, adapter, node = manifest["setup"]
    del manifest["setup"][2]  # The adapter has no step of its own.
    package = _package(tmp_path, "provider", manifest)
    (absent,) = discover((package,), tool_dirs=())
    assert absent["requirement"] == {
        "state": "not-found",
        "action": {"kind": "install", "url": claude["url"]},
    }
    _program(tmp_path, "claude")
    (setup,) = discover((package,), tool_dirs=(tmp_path,))
    _states([setup])
    assert setup["requirement"]["steps"] == [
        {"program": "claude-agent-acp", "label": "claude-agent-acp"},
        {"program": "node", "label": "Node.js", "action": {"kind": "install", "url": node["url"]}},
    ]
    # The first missing program has no step of its own, so the general step is offered.
    assert setup["requirement"]["action"] == {"kind": "install", "url": general["url"]}
    _program(tmp_path, "claude-agent-acp")
    (later,) = discover((package,), tool_dirs=(tmp_path,))
    assert later["requirement"]["missing"] == ["node"]
    assert later["requirement"]["action"] == {"kind": "install", "url": node["url"]}
    _program(tmp_path, "node")
    (ready,) = discover((package,), tool_dirs=(tmp_path,))
    assert "steps" not in ready["requirement"] and "action" not in ready["requirement"]
    # Without any install step a missing program has a label but no action.
    manifest["setup"] = []
    (package / "provider.json").write_text(json.dumps(manifest))
    (tmp_path / "node").unlink()
    (bare,) = discover((package,), tool_dirs=(tmp_path,))
    assert bare["requirement"]["steps"] == [{"program": "node", "label": "node"}]
    assert "action" not in bare["requirement"]


def test_builtin_ranges_match_the_connector_settings():
    # The core judges the listing from requires.versions and the connector judges initialize
    # from agentVersion, so a shipped manifest keeps the two ranges equal.
    checked = 0
    for provider_id in _BUILTIN:
        manifest = _fixture(provider_id)
        agent = manifest["connector"]["settings"].get("agentVersion")
        for tested in manifest["requires"].get("versions", {}).values():
            assert agent == {"minimum": tested["minimum"], "maximum": tested["maximum"]}
            checked += 1
    assert checked >= 1
    assert _fixture()["requires"]["versions"] == {"claude-agent-acp": _tested("0.109.0", "0.109.0")}


def _npm_adapter(tmp_path, package_json):
    """A Claude Code install whose adapter is an npm global package linked from ``bin``."""
    prefix = tmp_path.resolve() / "prefix"
    bin_dir = prefix / "bin"
    package = prefix / "lib/node_modules/@agentclientprotocol/claude-agent-acp"
    target = _program(package / "dist", "index.js")
    if package_json is not None:
        package_json(package / "package.json")
    (bin_dir).mkdir(mode=0o700, exist_ok=True)
    (bin_dir / "claude-agent-acp").symlink_to(os.path.relpath(target, bin_dir))
    for name in ("claude", "node"):
        _program(bin_dir, name)
    (entry,) = discover((_package(tmp_path, "claude", _fixture()),), tool_dirs=(bin_dir,))
    _schema("provider-listing").validate({"connectors": [entry]})
    return entry["requirement"]


def _package_json(name="@agentclientprotocol/claude-agent-acp", version="0.109.0"):
    return lambda path: path.write_text(json.dumps({"name": name, "version": version}))


@pytest.mark.parametrize("installed", ["0.119.1", "0.108.9", "0.109.0-beta.1"])
def test_an_adapter_outside_its_tested_range_needs_setup_before_a_start(tmp_path, installed):
    adapter = next(
        step for step in _fixture()["setup"] if step.get("program") == "claude-agent-acp"
    )
    install = {"kind": "install", "url": adapter["url"]}
    assert _npm_adapter(tmp_path, _package_json(version=installed)) == {
        "state": "needs-setup",
        "missing": ["claude-agent-acp"],
        "detail": "Install a tested version of Claude Agent ACP adapter (0.109.0).",
        "steps": [
            {
                "program": "claude-agent-acp",
                "label": "Claude Agent ACP adapter",
                "action": install,
                "version": {"installed": installed, "minimum": "0.109.0", "maximum": "0.109.0"},
            }
        ],
        "action": install,
    }


def test_a_range_is_named_in_the_detail_and_other_missing_programs_keep_theirs(tmp_path):
    manifest = _fixture()
    manifest["requires"]["versions"]["claude-agent-acp"] = _tested("0.109.0", "0.110.2")
    package = _package(tmp_path, "claude", manifest)
    adapter = _program(tmp_path / "adapter/dist", "index.js")
    _package_json(version="0.111.0")(tmp_path / "adapter/package.json")
    tools = tmp_path / "bin"
    recorded = {"claude": _program(tools, "claude"), "claude-agent-acp": adapter}
    (entry,) = discover((package,), tool_dirs=(tools,), recorded=lambda _: recorded)
    requirement = entry["requirement"]
    assert requirement["missing"] == ["claude-agent-acp", "node"]
    assert requirement["detail"] == (
        "The tool was found, but MACP cannot use some programs it needs yet."
    )
    assert requirement["steps"][0]["version"] == {
        "installed": "0.111.0",
        "minimum": "0.109.0",
        "maximum": "0.110.2",
    }
    assert "version" not in requirement["steps"][1]
    recorded["node"] = _program(tools, "node")
    (entry,) = discover((package,), tool_dirs=(tools,), recorded=lambda _: recorded)
    assert entry["requirement"]["missing"] == ["claude-agent-acp"]
    assert entry["requirement"]["detail"] == (
        "Install a tested version of Claude Agent ACP adapter (0.109.0 to 0.110.2)."
    )
    _package_json(version="0.110.2")(tmp_path / "adapter/package.json")
    (entry,) = discover((package,), tool_dirs=(tools,), recorded=lambda _: recorded)
    assert entry["requirement"]["state"] == "ready"


@pytest.mark.parametrize(
    "package_json",
    [
        _package_json(),
        _package_json(name="@example/other-adapter", version="0.119.1"),
        _package_json(version="next"),
        _package_json(version="1" * 61 + ".0.0"),
        lambda path: path.write_text(json.dumps({"name": "@agentclientprotocol/claude-agent-acp"})),
        lambda path: path.write_text("{"),
        lambda path: path.write_bytes(b" " * (64 * 1024 + 1)),
        lambda path: path.write_text("[" * 100000),
        lambda path: path.mkdir(),
        lambda path: os.mkfifo(path),
        lambda path: (
            _package_json(version="0.119.1")(path.parent / "real.json"),
            path.symlink_to("real.json"),
        ),
        lambda path: (_package_json(version="0.119.1")(path), path.chmod(0)),
        None,
    ],
    ids=[
        "tested",
        "other-package",
        "not-a-version",
        "overlong-version",
        "no-version",
        "malformed",
        "oversized",
        "deeply-nested",
        "folder",
        "fifo",
        "symlink",
        "unreadable",
        "absent",
    ],
)
def test_an_adapter_whose_version_cannot_be_read_is_listed_as_before(tmp_path, package_json):
    assert _npm_adapter(tmp_path, package_json)["state"] == "ready"


def test_a_package_json_without_a_name_is_skipped(tmp_path):
    def nested(path):
        _package_json(version="0.119.1")(path)
        (path.parent / "dist/package.json").write_text(json.dumps({"type": "module"}))

    assert _npm_adapter(tmp_path, nested)["missing"] == ["claude-agent-acp"]


def test_the_version_is_read_only_inside_the_package(tmp_path):
    # A package.json above node_modules, or more than six folders up, is never read.
    root = tmp_path / "project"
    _package_json(version="0.119.1")(root.parent / "package.json")
    deep = _program(root / "a/b/c/d/e/f", "index.js")
    assert manifests._package_version(deep, "@agentclientprotocol/claude-agent-acp") is None
    _package_json(version="0.119.1")(root / "package.json")
    assert manifests._package_version(deep, "@agentclientprotocol/claude-agent-acp") is None
    shallow = _program(root / "a/b/c/d/e", "index.js")
    assert manifests._package_version(shallow, "@agentclientprotocol/claude-agent-acp") == "0.119.1"
    inside = _program(tmp_path / "node_modules/adapter", "index.js")
    _package_json(version="0.119.1")(tmp_path / "package.json")
    assert manifests._package_version(inside, "@agentclientprotocol/claude-agent-acp") is None


def test_corrupt_missing_or_duplicate_candidates_leave_other_providers_visible(tmp_path):
    claude = _package(tmp_path, "claude", _fixture())
    codex = _package(tmp_path, "codex", _fixture("macp.codex"))
    missing = tmp_path / "missing"
    bad = _package(tmp_path, "bad", _fixture("macp.kiro"))
    path = bad / "provider.json"
    path.write_text('{"id":"macp.kiro","id":"macp.codex"}')
    candidates = (claude, missing, bad, codex)
    assert [item["id"] for item in discover(candidates, tool_dirs=())] == [_CLAUDE, "macp.codex"]
    with pytest.raises(ValueError, match="Invalid provider manifest"):
        inspect_manifest(bad)
    path.write_bytes(b" " * (64 * 1024 + 1))
    with pytest.raises(ValueError, match="byte limit"):
        inspect_manifest(bad)
    path.unlink()
    path.symlink_to(claude / "provider.json")
    with pytest.raises(OSError):
        inspect_manifest(bad)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(ValueError, match="regular file"):
        inspect_manifest(bad)
    assert [item["id"] for item in discover(candidates + (claude,), tool_dirs=())] == ["macp.codex"]
    with pytest.raises(ValueError, match="Too many"):
        load((claude,) * 65)


def test_located_returns_the_manifest_and_its_package(tmp_path):
    claude = _package(tmp_path, "claude", _fixture())
    codex = _package(tmp_path, "codex", _fixture("macp.codex"))
    again = _package(tmp_path, "again", _fixture("macp.codex"))
    assert registry.located(_CLAUDE, (claude, codex)) == (_fixture(), claude)
    assert registry.located("macp.codex", (claude, codex)) == (_fixture("macp.codex"), codex)
    assert registry.located("macp.unknown", (claude, codex)) is None
    assert registry.located("macp.codex", (claude, codex, again)) is None
    root = manifests.builtin_root()
    assert root is not None
    assert registry.located("macp.kiro") == (_fixture("macp.kiro"), root / "kiro")


class _NoNotices:
    condition = threading.RLock()

    def rows(self, *_args):
        return []

    def run(self, *_args):
        return None

    @contextmanager
    def write(self):
        yield


def test_listing_checks_the_runnable_connectors(tmp_path):
    # Without a required binary the tool counts as present, whatever this machine has.
    package = _package(tmp_path, "claude", {**_general_steps(_fixture()), "requires": {}})
    owner = Principal("human", "owner", None)
    reasons = {
        connectors: [
            entry["adapters"][0]["reason"]
            for entry in registry.listing(
                _NoNotices(), owner, packages=(package,), connectors=connectors
            )["connectors"]
        ]
        for connectors in (None, frozenset(), frozenset({"acp"}))
    }
    assert reasons == {
        None: ["unsupported"],
        frozenset(): ["later-version"],
        frozenset({"acp"}): ["unsupported"],
    }


def test_unrecognised_extensions_do_not_control_launch_or_projection(tmp_path):
    manifest = _fixture()
    manifest["executable"] = "/usr/bin/true"
    manifest["connector"]["settings"]["command"] = ["/usr/bin/true"]
    package = _package(tmp_path, "provider", manifest)
    actual = discover((package,), tool_dirs=())[0]
    assert "executable" not in actual
    assert actual["connector"] == "acp"
    assert "launch" not in actual["adapters"][0]
    assert actual["adapters"][0]["capabilities"]["values"] == {}


def test_provider_routes_gate_feature_and_persist_one_notice_per_owner():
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
                assert [entry["id"] for entry in response["connectors"]] == list(_BUILTIN)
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


def _program_manifest(**requires):
    return {**_general_steps(_fixture()), "requires": {"binary": "example-agent", **requires}}


def _program(folder, name, mode=0o700):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\n")
    path.chmod(mode)
    return path


@pytest.fixture
def program_store(tmp_path):
    store = Store(bootstrap_workspace(tmp_path / "workspace"), None)
    with closing(store.database):
        yield store


def _rows(store):
    with store.condition:
        return {
            (row["provider"], row["name"]): row["path"]
            for row in store.rows("SELECT * FROM provider_programs")
        }


def test_program_names_list_the_binary_then_the_other_programs():
    manifest = _program_manifest(programs=["example-agent-acp", "example-agent"])
    assert registry.program_names(manifest) == ("example-agent", "example-agent-acp")
    assert registry.program_names({**_fixture(), "requires": {}}) == ()


def test_detection_records_canonical_programs_only(tmp_path):
    home = tmp_path.resolve()
    bin_dir = home / ".local/bin"
    plain = _program(bin_dir, "example-agent")
    target = _program(home / ".local/share/example/versions/2.0.0", "example-agent-acp")
    (bin_dir / "example-agent-acp").symlink_to(target)
    manifest = _program_manifest(programs=["example-agent-acp"])
    found = program_records.detect_programs(manifest, (bin_dir,), home)
    assert {name: path for name, (path, _) in found.items()} == {
        "example-agent": plain,
        "example-agent-acp": target,
    }


def _group(monkeypatch, *others):
    """Make every group's members the service user plus ``others``."""
    user = pwd.getpwuid(os.geteuid()).pw_name
    entry = grp.struct_group(("example", "*", os.getegid(), [user, *others]))
    monkeypatch.setattr(program_records.grp, "getgrgid", lambda gid: entry)
    monkeypatch.setattr(program_records.pwd, "getpwall", lambda: [])


@pytest.mark.parametrize(
    "case", ["system-link", "group-writable", "open-folder", "group-folder", "not-executable"]
)
def test_detection_skips_unsafe_programs(tmp_path, monkeypatch, case):
    _group(monkeypatch, "example-other-user")
    home = tmp_path.resolve()
    bin_dir = home / "bin"
    bin_dir.mkdir()
    if case == "system-link":
        (bin_dir / "example-agent").symlink_to("/usr/bin/true")
    elif case == "group-writable":
        _program(bin_dir, "example-agent", 0o720)
    elif case == "not-executable":
        _program(bin_dir, "example-agent", 0o600)
    else:
        _program(bin_dir, "example-agent")
        bin_dir.chmod(0o777 if case == "open-folder" else 0o770)
    try:
        assert program_records.detect_programs(_program_manifest(), (bin_dir,), home) == {}
    finally:
        bin_dir.chmod(0o700)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("relative", "not-absolute"),
        ("link", "not-canonical"),
        ("absent", "not-found"),
        ("folder", "not-regular"),
        ("not-executable", "not-executable"),
        ("group-writable", "file-writable"),
        ("open-folder", "folder-writable"),
        ("shared-folder", "folder-shared-group"),
    ],
)
def test_check_program_names_a_fixed_reason(tmp_path, monkeypatch, case, reason):
    _group(monkeypatch, "example-other-user")
    folder = tmp_path.resolve() / "private-folder"
    program = _program(folder, "example-agent")
    path = {
        "relative": Path("private-folder/example-agent"),
        "absent": folder / "absent",
        "folder": folder,
    }.get(case, program)
    if case == "link":
        path = folder / "example-link"
        path.symlink_to(program)
    elif case == "not-executable":
        program.chmod(0o600)
    elif case == "group-writable":
        program.chmod(0o720)
    elif case in ("open-folder", "shared-folder"):
        folder.chmod(0o777 if case == "open-folder" else 0o770)
    try:
        assert program_records.check_program(path) == (None, reason)
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("others", [(), ("root",)])
def test_a_group_writable_folder_passes_when_no_one_else_is_in_the_group(
    tmp_path, monkeypatch, others
):
    # On macOS the admin group that owns Homebrew's folders also lists root.
    _group(monkeypatch, *others)
    folder = tmp_path.resolve() / "shared"
    program = _program(folder, "example-agent")
    folder.chmod(0o770)
    identity, reason = program_records.check_program(program)
    assert reason is None and identity is not None


def test_a_group_member_by_primary_group_shares_the_folder(tmp_path, monkeypatch):
    _group(monkeypatch)
    other = pwd.struct_passwd(
        ("example-other-user", "*", 4242, os.getegid(), "", "/nonexistent", "/bin/false")
    )
    monkeypatch.setattr(program_records.pwd, "getpwall", lambda: [other])
    folder = tmp_path.resolve() / "shared"
    program = _program(folder, "example-agent")
    folder.chmod(0o770)
    assert program_records.check_program(program) == (None, "folder-shared-group")


def test_an_unknown_group_shares_the_folder(tmp_path, monkeypatch):
    def unknown(gid):
        raise KeyError(gid)

    monkeypatch.setattr(program_records.grp, "getgrgid", unknown)
    folder = tmp_path.resolve() / "shared"
    program = _program(folder, "example-agent")
    folder.chmod(0o770)
    assert program_records.check_program(program) == (None, "folder-shared-group")


@pytest.mark.parametrize(
    "tree",
    [
        "lib/node_modules/@example/agent-acp/dist",
        "Cellar/example-agent/1.0/bin",
        "Caskroom/example-agent/1.0",
    ],
)
def test_detection_records_the_target_of_a_package_manager_link(tmp_path, tree):
    prefix = tmp_path.resolve() / "prefix"
    bin_dir = prefix / "bin"
    bin_dir.mkdir(mode=0o700, parents=True)
    target = _program(prefix / tree, "example-agent.js")
    (bin_dir / "example-agent").symlink_to(os.path.relpath(target, bin_dir))
    found = program_records.detect_programs(_program_manifest(), (bin_dir,), None)
    assert {name: path for name, (path, _) in found.items()} == {"example-agent": target}


@pytest.mark.parametrize(
    "case", ["outside-prefix", "other-tree", "not-a-bin-folder", "unsafe-target"]
)
def test_detection_rejects_other_links(tmp_path, case):
    base = tmp_path.resolve()
    prefix = base / "prefix"
    bin_dir = prefix / ("tools" if case == "not-a-bin-folder" else "bin")
    bin_dir.mkdir(mode=0o700, parents=True)
    tree = {
        "outside-prefix": base / "elsewhere/lib/node_modules/agent",
        "other-tree": prefix / "share/agent",
    }.get(case, prefix / "lib/node_modules/agent")
    target = _program(tree, "example-agent.js", 0o720 if case == "unsafe-target" else 0o700)
    (bin_dir / "example-agent").symlink_to(target)
    assert program_records.detect_programs(_program_manifest(), (bin_dir,), None) == {}


def test_detection_tries_each_trusted_folder_in_order(tmp_path):
    home = tmp_path.resolve()
    _program(home / "first", "example-agent", 0o720)
    second = _program(home / "second", "example-agent")
    _program(home / "third", "example-agent")
    folders = (home / "absent", home / "first", home / "second", home / "third")
    found = program_records.detect_programs(_program_manifest(), folders, home)
    assert {name: path for name, (path, _) in found.items()} == {"example-agent": second}


def test_detection_ignores_undeclared_programs(tmp_path):
    home = tmp_path.resolve()
    _program(home / "bin", "example-other")
    assert program_records.detect_programs(_program_manifest(), (home / "bin",), home) == {}


def test_recorded_programs_drop_changed_records(tmp_path, program_store):
    folder = tmp_path.resolve() / "install"
    names = ("example-agent", "example-agent-acp", "example-agent-tool")
    manifest = _program_manifest(programs=list(names[1:]))
    paths = {name: _program(folder, name) for name in names}
    assert registry.record_programs(program_store, manifest, paths) == paths
    assert registry.recorded_programs(program_store, manifest) == paths
    paths["example-agent"].unlink()
    replaced = paths["example-agent-acp"]
    replaced.unlink()
    _program(folder, replaced.name)
    paths["example-agent-tool"].chmod(0o720)
    dropped = []
    found = registry.recorded_programs(
        program_store, manifest, dropped=lambda *entry: dropped.append(entry)
    )
    assert found == {}
    assert sorted(dropped) == [
        ("example-agent", "not-found"),
        ("example-agent-acp", "changed"),
        ("example-agent-tool", "file-writable"),
    ]
    narrowed = _program_manifest()
    _program(folder, "example-agent")
    assert registry.recorded_programs(program_store, narrowed) == {}


class _Renumbered:
    """A file's status after a restart that gave its volume a new device number."""

    def __init__(self, info):
        self._info = info

    def __getattr__(self, name):
        return getattr(self._info, name)

    @property
    def st_dev(self):
        return self._info.st_dev + 1


def test_a_renumbered_volume_keeps_the_record(tmp_path, monkeypatch, program_store):
    manifest = _program_manifest()
    program = _program(tmp_path.resolve() / "install", "example-agent")
    registry.record_programs(program_store, manifest, {"example-agent": program})
    before = program_records.check_program(program)
    status = os.stat

    def renumbered(path, *args, **kwargs):
        info = status(path, *args, **kwargs)
        return _Renumbered(info) if Path(path) == program else info

    monkeypatch.setattr(os, "stat", renumbered)
    assert os.stat(program).st_dev != status(program).st_dev
    assert program_records.check_program(program) == before
    dropped = []
    found = registry.recorded_programs(
        program_store, manifest, dropped=lambda *entry: dropped.append(entry)
    )
    assert (found, dropped) == ({"example-agent": program}, [])


def test_a_program_rewritten_in_place_is_changed(tmp_path, program_store):
    manifest = _program_manifest()
    program = _program(tmp_path.resolve() / "install", "example-agent")
    registry.record_programs(program_store, manifest, {"example-agent": program})
    inode = program.stat().st_ino
    with program.open("a") as file:
        file.write("exit 0\n")
    # The same inode on the same volume: the earlier device and inode identity missed this.
    assert program.stat().st_ino == inode
    dropped = []
    found = registry.recorded_programs(
        program_store, manifest, dropped=lambda *entry: dropped.append(entry)
    )
    assert (found, dropped) == ({}, [("example-agent", "changed")])


def _identities(store):
    with store.condition:
        return {
            row["name"]: row["identity"]
            for row in store.rows("SELECT name, identity FROM provider_programs")
        }


def _earlier(store, name, identity):
    """Write a record's identity in the format of an earlier version."""
    with store.condition, store.write():
        store.run("UPDATE provider_programs SET identity = ? WHERE name = ?", identity, name)


def test_an_earlier_record_still_names_its_file_and_is_upgraded_on_use(tmp_path, program_store):
    names = ("example-agent", "example-agent-acp")
    manifest = _program_manifest(programs=[names[1]])
    folder = tmp_path.resolve() / "install"
    paths = {name: _program(folder, name) for name in names}
    registry.record_programs(program_store, manifest, paths)
    current = _identities(program_store)
    info = {name: path.stat() for name, path in paths.items()}
    # Recorded before a restart renumbered the volume: another device, the same inode.
    _earlier(program_store, names[0], f"{info[names[0]].st_dev + 1}:{info[names[0]].st_ino}")
    # A different file was recorded under this name.
    _earlier(program_store, names[1], f"{info[names[1]].st_dev}:{info[names[1]].st_ino + 1}")
    earlier = _identities(program_store)
    dropped = []
    found = registry.recorded_programs(
        program_store, manifest, dropped=lambda *entry: dropped.append(entry)
    )
    assert (found, dropped) == ({names[0]: paths[names[0]]}, [(names[1], "changed")])
    # Reading alone writes nothing.
    assert _identities(program_store) == earlier
    registry.recorded_programs(program_store, manifest, upgrade=True)
    assert _identities(program_store) == {names[0]: current[names[0]], names[1]: earlier[names[1]]}
    assert registry.recorded_programs(program_store, manifest) == {names[0]: paths[names[0]]}


def test_an_owner_listing_upgrades_an_earlier_install_record(tmp_path, monkeypatch, program_store):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: ())
    manifest = _program_manifest()
    package = _package(home, "provider", manifest)
    installed = _program(home / "install", "example-agent")
    registry.record_programs(program_store, manifest, {"example-agent": installed})
    current = _identities(program_store)
    info = installed.stat()
    _earlier(program_store, "example-agent", f"{info.st_dev + 1}:{info.st_ino}")
    owner = program_store.authenticate(program_store.workspace.human.token)
    with program_store.condition:
        listed = registry.listing(program_store, owner, packages=(package,))
    assert _states(listed["connectors"]) == [("ready", None)]
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(installed)}
    assert _identities(program_store) == current


@pytest.mark.parametrize(
    ("case", "reason"),
    [("relative", "not-absolute"), ("undeclared", "undeclared"), ("missing", "not-found")],
)
def test_record_programs_rejects_invalid_entries_without_the_path(
    tmp_path, program_store, case, reason
):
    manifest = _program_manifest()
    secret = tmp_path.resolve() / "private-folder"
    valid = _program(secret, "example-agent")
    programs = {
        "relative": {"example-agent": Path("private-folder/example-agent")},
        "undeclared": {"example-agent": valid, "example-other": valid},
        "missing": {"example-agent": secret / "absent"},
    }[case]
    registry.record_programs(program_store, manifest, {"example-agent": valid})
    with pytest.raises(ValueError, match=f"^Invalid provider program: {reason}$") as raised:
        registry.record_programs(program_store, manifest, programs)
    assert "private-folder" not in str(raised.value)
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(valid)}


def test_owner_listing_records_programs_and_agent_listing_does_not(
    tmp_path, monkeypatch, program_store
):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    bin_dir = home / ".local/bin"
    found = _program(bin_dir, "example-agent")
    monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: (bin_dir,))
    package = _package(home, "provider", _program_manifest())
    owner = program_store.authenticate(program_store.workspace.human.token)
    agent = program_store.authenticate(program_store.workspace.agents[0].token)
    with program_store.condition:
        registry.listing(program_store, agent, packages=(package,))
    assert _rows(program_store) == {}
    with program_store.condition:
        # An agent listing reads the records and never writes them.
        listed = registry.listing(program_store, agent, packages=(package,))
    assert _states(listed["connectors"]) == [("needs-setup", ["example-agent"])]
    with program_store.condition:
        listed = registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(found)}
    assert _states(listed["connectors"]) == [("ready", None)]


def test_owner_listing_keeps_valid_records_and_replaces_broken_ones(
    tmp_path, monkeypatch, program_store
):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    bin_dir = home / ".local/bin"
    detected = _program(bin_dir, "example-agent")
    monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: (bin_dir,))
    manifest = _program_manifest()
    package = _package(home, "provider", manifest)
    installed = _program(home / "install", "example-agent")
    registry.record_programs(program_store, manifest, {"example-agent": installed})
    owner = program_store.authenticate(program_store.workspace.human.token)
    with program_store.condition:
        registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(installed)}
    installed.unlink()
    with program_store.condition:
        registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(detected)}
    detected.unlink()
    with program_store.condition:
        registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {}


def test_owner_listing_follows_a_versioned_link_the_installer_moves(
    tmp_path, monkeypatch, program_store
):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(mode=0o700, parents=True)
    versions = home / ".local/share/example/versions"
    old = _program(versions / "1.0.0", "example-agent")
    link = bin_dir / "example-agent"
    link.symlink_to(old)
    monkeypatch.setattr(manifests, "trusted_tool_dirs", lambda: (bin_dir,))
    package = _package(home, "provider", _program_manifest())
    owner = program_store.authenticate(program_store.workspace.human.token)
    with program_store.condition:
        registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(old)}
    # An update links a newer version and keeps the old file, which still passes every check.
    new = _program(versions / "2.0.0", "example-agent")
    link.unlink()
    link.symlink_to(new)
    with program_store.condition:
        registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {(_CLAUDE, "example-agent"): str(new)}
    # Once detection no longer finds the program, its detected record goes too.
    link.unlink()
    with program_store.condition:
        registry.listing(program_store, owner, packages=(package,))
    assert _rows(program_store) == {}
    assert old.exists() and new.exists()
