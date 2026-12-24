"""Provider registry: bounded reads of provider manifests. Nothing in a manifest runs code.

A provider package is a folder holding ``provider.json`` and, if it needs one, its own
program. The built-in providers are manifests only. The registry learns everything about an
agent tool (its binary, its connector and launch command, its capabilities and its endpoint
label) from the manifest and never executes anything to find out.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path
from urllib.parse import urlsplit

from macpd.store.kernel import Object, Principal, Store
from macpd.store.wire import WireError, forbidden, missing, utc_now

from .levels import permission_levels, public_level

MANIFEST = "provider.json"
MANIFEST_LIMIT = 64 * 1024
PACKAGE_LIMIT = 64
# A pack's PNG icon: at most this many bytes and this many pixels on each side.
ICON_LIMIT = 16 * 1024
ICON_PIXELS = 256
_PNG = b"\x89PNG\r\n\x1a\n"
# The highest minor of process protocol major 1 that the core speaks.
PROVIDER_API_MINOR = 0
# The attester recorded for owner acceptance. A provider may not use it as its id.
_RESERVED_IDS = frozenset({"owner"})
# Every provider is listed with one way in: starting a new managed session.
_START = {"id": "start", "kind": "managed", "label": "Start a new session"}
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?")
# A plain release, the only form a tested range compares.
_RELEASE = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
# An npm package's package.json: at most this many bytes, at most this many folders up.
PACKAGE_JSON_LIMIT = 64 * 1024
_PACKAGE_DEPTH = 6
_INSTALLED_LIMIT = 64


def builtin_root() -> Path | None:
    """The folder of built-in provider packages, found by path and never imported.

    An installed wheel places it beside the ``macpd`` package; a source checkout keeps it at
    the repository root, beside ``src``.
    """
    base = Path(__file__).resolve().parents[2]
    candidates = [base / "providers"]
    if base.name == "src":
        candidates.append(base.parent / "providers")
    return next((root for root in candidates if root.is_dir()), None)


def _manifest(raw: bytes) -> Object:
    # At runtime the API package is initialized, including when callers inspect manifests directly.
    from macpd.api.validation import body

    from .programs import program_names

    if len(raw) > MANIFEST_LIMIT:
        raise ValueError("Provider manifest exceeds the byte limit")
    try:
        value = body("provider-manifest", raw)
    except WireError as error:
        raise ValueError("Invalid provider manifest") from error
    if value["id"] in _RESERVED_IDS:
        raise ValueError("Reserved provider identity")
    if value["providerApi"]["minMinor"] > PROVIDER_API_MINOR:
        raise ValueError("Unsupported provider API")
    for action in value["setup"]:
        url = action["url"]
        if any(character.isspace() or ord(character) < 32 for character in url) or "\\" in url:
            raise ValueError("Invalid provider setup URL")
        uri = urlsplit(url)
        if not uri.hostname or uri.username is not None or uri.password is not None:
            raise ValueError("Invalid provider setup URL")
        # Accessing the parsed port rejects malformed or out-of-range ports.
        _ = uri.port
    # A program's own step names a declared program, and each program has one install step.
    declared = set(program_names(value))
    installs: set[str] = set()
    for action in value["setup"]:
        program = action.get("program")
        if program is None:
            continue
        if program not in declared or (action["kind"] == "install" and program in installs):
            raise ValueError("Invalid provider setup step")
        if action["kind"] == "install":
            installs.add(program)
    # A tested range names a declared program and does not run backwards.
    for name, tested in value["requires"].get("versions", {}).items():
        if name not in declared or _release(tested["minimum"]) > _release(tested["maximum"]):
            raise ValueError("Invalid program version range")
    # Level ids are unique. The schema makes a level MACP lets run commands say so.
    levels = value.get("permissionLevels", ())
    if len({level["id"] for level in levels}) != len(levels):
        raise ValueError("Invalid permission level")
    return value


def _release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _package_version(path: Path, package: str) -> str | None:
    """The version of the npm package that holds ``path``, read without running anything.

    From the program's folder, at most six folders up and never past a ``node_modules``
    folder, each ``package.json`` is read with a bounded, no-follow, regular-file read. The
    first one with a ``name`` decides: its version counts only when that name is ``package``.
    """
    for folder in (path.parent, *path.parent.parents)[:_PACKAGE_DEPTH]:
        if folder.name == "node_modules":
            return None
        try:
            fd = os.open(folder / "package.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    return None
                raw = handle.read(PACKAGE_JSON_LIMIT + 1)
            if len(raw) > PACKAGE_JSON_LIMIT:
                return None
            value = json.loads(raw)
        except (OSError, RecursionError, ValueError):
            return None
        if not isinstance(value, dict) or not isinstance(value.get("name"), str):
            continue
        version = value.get("version")
        if (
            value["name"] != package
            or not isinstance(version, str)
            or len(version) > _INSTALLED_LIMIT
            or not _VERSION.fullmatch(version)
        ):
            return None
        return version
    return None


def _outside(version: str, tested: Mapping[str, str]) -> bool:
    """Whether an installed version is outside its tested range; a prerelease always is."""
    if not _RELEASE.fullmatch(version):
        return True
    release = _release(version)
    return not _release(tested["minimum"]) <= release <= _release(tested["maximum"])


def _icon_image(manifest: Object, package: Path) -> str | None:
    """The pack's PNG icon as a data URL, or None when it is absent or fails a check.

    The file is read with a bounded, no-follow, regular-file read; only its signature and
    header are inspected, and it is never decoded.
    """
    name = manifest.get("iconFile")
    if not isinstance(name, str):
        return None
    try:
        fd = os.open(package / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(ICON_LIMIT + 1)
    except OSError:
        return None
    if len(raw) > ICON_LIMIT or len(raw) < 24 or not raw.startswith(_PNG) or raw[12:16] != b"IHDR":
        return None
    width = int.from_bytes(raw[16:20], "big")
    height = int.from_bytes(raw[20:24], "big")
    if not (1 <= width <= ICON_PIXELS and 1 <= height <= ICON_PIXELS):
        return None
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def inspect_manifest(package: Path) -> Object:
    """Inspect one unpacked provider package through a bounded, regular-file read."""
    fd = os.open(package / MANIFEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Provider manifest must be a regular file")
        return _manifest(handle.read(MANIFEST_LIMIT + 1))


def _builtin_packages() -> tuple[Path, ...]:
    root = builtin_root()
    if root is None:
        return ()
    try:
        folders = sorted(
            entry for entry in root.iterdir() if entry.is_dir() and not entry.is_symlink()
        )
    except OSError:
        return ()
    return tuple(folders[:PACKAGE_LIMIT])


def _load(packages: tuple[Path, ...] | None) -> dict[str, tuple[Object, Path]]:
    if packages is None:
        packages = _builtin_packages()
    elif len(packages) > PACKAGE_LIMIT:
        raise ValueError("Too many provider packages")
    manifests: dict[str, tuple[Object, Path]] = {}
    duplicates = set()
    for package in packages:
        try:
            manifest = inspect_manifest(package)
        except (OSError, RuntimeError, ValueError):
            continue
        provider_id = manifest["id"]
        if provider_id in manifests:
            duplicates.add(provider_id)
        manifests[provider_id] = (manifest, package)
    for provider_id in duplicates:
        del manifests[provider_id]
    return dict(sorted(manifests.items()))


def load(packages: tuple[Path, ...] | None = None) -> dict[str, Object]:
    """Valid manifests by provider id: built-in by default, or up to 64 selected packages.

    A malformed, oversized, irregular or unsupported manifest is left out, and so is every
    manifest of an id that more than one package claims.
    """
    return {provider_id: manifest for provider_id, (manifest, _) in _load(packages).items()}


def provider(provider_id: str, packages: tuple[Path, ...] | None = None) -> Object | None:
    """One provider's manifest, or None if no valid package declares it."""
    return load(packages).get(provider_id)


def located(
    provider_id: str, packages: tuple[Path, ...] | None = None
) -> tuple[Object, Path] | None:
    """One provider's manifest and its package folder, or None if no valid package declares it.

    The folder is where a provider ``command`` resolves.
    """
    return _load(packages).get(provider_id)


def label(manifest: Object) -> str:
    """The free-text label of endpoints the provider starts or attests."""
    return str(manifest.get("label", manifest["id"]))


def trusted_tool_dirs() -> tuple[Path, ...]:
    """Fixed Dock-launch defaults, independent of the service process's PATH."""
    return (
        Path.home() / ".local/bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    )


def _versioned_install(target: Path, home: Path | None) -> bool:
    """A native installer's link: a file under home with a version folder or name on its path."""
    if home is None or not target.is_relative_to(home):
        return False
    return any(_VERSION.fullmatch(part) for part in target.relative_to(home).parts)


def _present(binary: str, tool_dirs: tuple[Path, ...]) -> bool:
    """Whether the agent tool is on this machine at all: a file by that name in a tool folder."""
    for directory in tool_dirs:
        try:
            if (directory / binary).resolve(strict=True).is_file():
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def _requirement(
    manifest: Object,
    tool_dirs: tuple[Path, ...],
    recorded: Mapping[str, Path],
    runnable: bool,
) -> Object:
    """The provider's setup state, which clients display.

    ``recorded`` maps the provider's programs that are found and recorded to their paths. A
    recorded program whose readable version is outside its tested range still needs setup.
    """
    from .programs import program_names

    if not runnable:
        return {
            "state": "later-version",
            "detail": "This version of MACP cannot run this provider.",
        }
    binary = manifest["requires"].get("binary")
    ranges = manifest["requires"].get("versions", {})
    unrecorded = {name for name in program_names(manifest) if name not in recorded}
    versions: dict[str, Object] = {}
    for name, tested in ranges.items():
        installed = (
            None if name not in recorded else _package_version(recorded[name], tested["package"])
        )
        if installed is not None and _outside(installed, tested):
            versions[name] = {
                "installed": installed,
                "minimum": tested["minimum"],
                "maximum": tested["maximum"],
            }
    missing = [name for name in program_names(manifest) if name in unrecorded or name in versions]
    requirement: Object
    if binary is not None and binary in unrecorded and not _present(binary, tool_dirs):
        requirement = {"state": "not-found"}
    elif missing:
        requirement = {
            "state": "needs-setup",
            "missing": missing,
            "detail": "The tool was found, but MACP cannot use some programs it needs yet.",
        }
    else:
        return {
            "state": "ready",
            "detail": "Every program it needs was found. "
            "Its version and sign-in are checked when a session starts.",
        }
    # Each program's own install step, and the general one for anything without its own.
    installs = {
        action.get("program"): {"kind": "install", "url": action["url"]}
        for action in reversed(manifest["setup"])
        if action["kind"] == "install"
    }
    general = installs.get(None)
    if requirement["state"] == "needs-setup":
        labels = {
            action["program"]: action["label"]
            for action in manifest["setup"]
            if "program" in action and action["kind"] == "install"
        }
        requirement["steps"] = [
            {
                "program": name,
                "label": labels.get(name, name),
                **({"action": installs[name]} if name in installs else {}),
                **({"version": versions[name]} if name in versions else {}),
            }
            for name in missing
        ]
        if not unrecorded:
            name = missing[0]
            tested = versions[name]
            span = tested["minimum"]
            if tested["maximum"] != span:
                span = f"{span} to {tested['maximum']}"
            requirement["detail"] = (
                f"Install a tested version of {labels.get(name, name)} ({span})."
            )
        first = missing[0]
    else:
        first = binary
    install = installs.get(first, general)
    if install is not None:
        requirement["action"] = install
    return requirement


def _description(
    manifest: Object,
    package: Path,
    tool_dirs: tuple[Path, ...],
    recorded: Mapping[str, Path],
    connectors: AbstractSet[str] | None,
) -> Object:
    runnable = connectors is None or manifest["connector"]["id"] in connectors
    requirement = _requirement(manifest, tool_dirs, recorded, runnable)
    # The start entry's reason is the session-start reason code, not a setup state.
    if not runnable:
        reason = "later-version"
    elif requirement["state"] != "ready":
        reason = "not-installed"
    else:
        reason = "unsupported"  # Presence alone provides no version or capability proof.
    entry: Object = {
        "id": manifest["id"],
        "name": manifest["name"],
        "publisher": manifest["publisher"],
        "description": manifest["description"],
        "connector": manifest["connector"]["id"],
        "icon": manifest["icon"],
    }
    image = _icon_image(manifest, package)
    if image is not None:
        entry["iconImage"] = image
    return {
        **entry,
        "requirement": requirement,
        "permissionLevels": [public_level(level) for level in permission_levels(manifest)],
        "notice": {"text": manifest["notice"], "acknowledged": False},
        "adapters": [
            {
                **_START,
                "available": False,
                "reason": reason,
                "capabilities": {"v": 1, "values": {}, "assumed": [], "failed": []},
            }
        ],
    }


def discover(
    packages: tuple[Path, ...] | None = None,
    *,
    tool_dirs: tuple[Path, ...] | None = None,
    connectors: AbstractSet[str] | None = None,
    recorded: Callable[[Object], Mapping[str, Path]] | None = None,
) -> list[Object]:
    """Describe the listed providers for display, without running anything.

    ``connectors`` is the set of connector ids the process host can run. A provider whose
    connector is not in it is listed as needing a later version. Without the set, the
    connector is not checked. ``recorded`` gives a provider's recorded programs and their
    paths; without it, the programs detection would record count.
    """
    from .programs import detect_programs

    home = None
    if tool_dirs is None:
        tool_dirs = trusted_tool_dirs()
        home = Path.home()
    if len(tool_dirs) > 16 or any(not directory.is_absolute() for directory in tool_dirs):
        raise ValueError("Expected up to 16 absolute trusted tool directories")
    found = tool_dirs, home
    return [
        _description(
            manifest,
            package,
            tool_dirs,
            {name: path for name, (path, _) in detect_programs(manifest, *found).items()}
            if recorded is None
            else dict(recorded(manifest)),
            connectors,
        )
        for manifest, package in _load(packages).values()
    ]


def listing(
    store: Store,
    principal: Principal,
    *,
    packages: tuple[Path, ...] | None = None,
    connectors: AbstractSet[str] | None = None,
) -> Object:
    """List providers for display. An owner listing also records where each provider's
    programs are installed, so a later session start never searches ``PATH``. The caller
    holds the store condition."""
    from .programs import recorded_programs, refresh_programs

    if principal.owner and principal.scope is None:
        refresh_programs(store, load(packages).values(), trusted_tool_dirs(), Path.home())
    providers = discover(
        packages,
        connectors=connectors,
        recorded=lambda manifest: recorded_programs(store, manifest),
    )
    acknowledged = {
        row["connector"]
        for row in store.rows(
            "SELECT connector FROM connector_notices WHERE owner = ?", principal.endpoint_id
        )
    }
    for entry in providers:
        entry["notice"]["acknowledged"] = entry["id"] in acknowledged
    return {"connectors": providers}


def acknowledge(
    store: Store,
    principal: Principal,
    provider_id: str,
    *,
    packages: tuple[Path, ...] | None = None,
) -> Object:
    if not principal.owner or principal.scope is not None:
        raise forbidden()
    if provider(provider_id, packages) is None:
        raise missing()
    with store.write():
        store.run(
            """INSERT INTO connector_notices (connector, owner, acknowledged)
               VALUES (?, ?, ?) ON CONFLICT(connector, owner) DO NOTHING""",
            provider_id,
            principal.endpoint_id,
            utc_now(),
        )
    return {"acknowledged": True}
