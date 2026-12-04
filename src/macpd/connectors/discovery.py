"""Bounded connector discovery. Nothing in a manifest can authorize execution."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Set as AbstractSet
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from macpd.store.kernel import Object, Principal, Store
from macpd.store.wire import WireError, forbidden, missing, utc_now

MANIFEST_LIMIT = 64 * 1024
_BINARIES = {
    "macp.claude-code": "claude",
    "macp.codex": "codex",
    "macp.kiro": "kiro-cli",
}
_DRIVERS = frozenset({"acp", "claude-stream", "mailbox-watch", "fake"})
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?")


def _manifest(raw: bytes, expected_id: str | None = None) -> Object:
    # At runtime the API package is initialized, including when callers inspect manifests directly.
    from macpd.api.validation import body

    if len(raw) > MANIFEST_LIMIT:
        raise ValueError("Connector manifest exceeds the byte limit")
    try:
        value = body("connector-manifest", raw)
    except WireError as error:
        raise ValueError("Invalid connector manifest") from error
    if expected_id is not None and value["id"] != expected_id:
        raise ValueError("Unexpected connector identity")
    if len({item["id"] for item in value["adapters"]}) != len(value["adapters"]):
        raise ValueError("Duplicate connector adapter")
    for action in value["setup"]:
        url = action["url"]
        if any(character.isspace() or ord(character) < 32 for character in url) or "\\" in url:
            raise ValueError("Invalid connector setup URL")
        uri = urlsplit(url)
        if not uri.hostname or uri.username is not None or uri.password is not None:
            raise ValueError("Invalid connector setup URL")
        # Accessing the parsed port rejects malformed or out-of-range ports.
        _ = uri.port
    return value


def inspect_manifest(package: Path) -> Object:
    """Inspect a selected unpacked package through a bounded, regular-file read."""
    fd = os.open(package / "connector.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Connector manifest must be a regular file")
        return _manifest(handle.read(MANIFEST_LIMIT + 1))


def trusted_tool_dirs() -> tuple[Path, ...]:
    """Fixed Dock-launch defaults, independent of the service process's PATH."""
    return (
        Path.home() / ".local/bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    )


def _native_install(binary: str, target: Path, home: Path | None) -> bool:
    if home is None:
        return False
    if binary == "claude":
        return (
            target.parent == home / ".local/share/claude/versions"
            and _VERSION.fullmatch(target.name) is not None
        )
    if binary == "codex":
        release = target.parent.parent
        return (
            target == release / "bin/codex"
            and release.parent == home / ".codex/packages/standalone/releases"
            and _VERSION.fullmatch(release.name) is not None
        )
    return False


def _executable(manifest: Object, tool_dirs: tuple[Path, ...], home: Path | None) -> Path | None:
    binary = _BINARIES.get(manifest["id"])
    if binary is None or binary != manifest["requires"]["binary"]:
        return None
    for directory in tool_dirs:
        try:
            root = directory.resolve(strict=True)
            target = (root / binary).resolve(strict=True)
            registered = target == root / binary or _native_install(binary, target, home)
            if registered and target.is_file() and os.access(target, os.X_OK):
                return target
        except (OSError, RuntimeError):
            continue
    return None


def _description(
    manifest: Object,
    executable: Path | None,
    drivers: AbstractSet[str],
) -> Object:
    requirement: Object
    if executable is None:
        requirement = {"state": "not-installed"}
        install = next(
            (action for action in manifest["setup"] if action["kind"] == "install"), None
        )
        if install is not None:
            requirement["action"] = {"kind": "install", "url": install["url"]}
    else:
        requirement = {
            "state": "unverified",
            "detail": "The tool was found. Its version and sign-in still need to be checked.",
        }
    adapters = []
    for adapter in manifest["adapters"]:
        if adapter["driver"] not in drivers:
            reason = "later-version"
        elif manifest["adapterApi"]["minMinor"] > 0:
            reason = "unsupported"
        elif executable is None:
            reason = "not-installed"
        else:
            reason = "unsupported"  # Presence alone provides no version or capability proof.
        adapters.append(
            {
                "id": adapter["id"],
                "kind": adapter["kind"],
                "label": adapter["label"],
                "available": False,
                "reason": reason,
                "capabilities": {"v": 1, "values": {}, "assumed": [], "failed": []},
            }
        )
    return {
        "id": manifest["id"],
        "name": manifest["name"],
        "publisher": manifest["publisher"],
        "description": manifest["description"],
        "icon": manifest["icon"],
        "requirement": requirement,
        "notice": {"text": manifest["notice"], "acknowledged": False},
        "adapters": adapters,
    }


def discover(
    packages: tuple[Path, ...] | None = None,
    *,
    tool_dirs: tuple[Path, ...] | None = None,
    drivers: AbstractSet[str] = _DRIVERS,
) -> list[Object]:
    """Read packaged manifests by default, or up to 64 explicitly selected local packages."""
    if packages is not None and len(packages) > 64:
        raise ValueError("Too many connector packages")
    home = None
    if tool_dirs is None:
        tool_dirs = trusted_tool_dirs()
        home = Path.home()
    if len(tool_dirs) > 16 or any(not directory.is_absolute() for directory in tool_dirs):
        raise ValueError("Expected up to 16 absolute trusted tool directories")

    manifests = {}
    if packages is None:
        for connector_id in _BINARIES:
            resource = files("macpd.api").joinpath(
                f"builtin-{connector_id.removeprefix('macp.')}.json"
            )
            try:
                with resource.open("rb") as handle:
                    manifests[connector_id] = _manifest(
                        handle.read(MANIFEST_LIMIT + 1), connector_id
                    )
            except (OSError, RuntimeError, ValueError):
                continue
    else:
        duplicates = set()
        for package in packages:
            try:
                manifest = inspect_manifest(package)
            except (OSError, RuntimeError, ValueError):
                continue
            connector_id = manifest["id"]
            if connector_id in manifests:
                duplicates.add(connector_id)
            manifests[connector_id] = manifest
        for connector_id in duplicates:
            del manifests[connector_id]

    return [
        _description(manifest, _executable(manifest, tool_dirs, home), drivers)
        for _, manifest in sorted(manifests.items())
    ]


def listing(store: Store, principal: Principal) -> Object:
    connectors = discover()
    acknowledged = {
        row["connector"]
        for row in store.rows(
            "SELECT connector FROM connector_notices WHERE owner = ?", principal.endpoint_id
        )
    }
    for connector in connectors:
        connector["notice"]["acknowledged"] = connector["id"] in acknowledged
    return {"connectors": connectors}


def acknowledge(store: Store, principal: Principal, connector_id: str) -> Object:
    if principal.kind != "human" or principal.scope is not None:
        raise forbidden()
    if not any(connector["id"] == connector_id for connector in discover()):
        raise missing()
    with store.write():
        store.run(
            """INSERT INTO connector_notices (connector, owner, acknowledged)
               VALUES (?, ?, ?) ON CONFLICT(connector, owner) DO NOTHING""",
            connector_id,
            principal.endpoint_id,
            utc_now(),
        )
    return {"acknowledged": True}
