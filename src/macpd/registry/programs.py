"""Install-time program records: the absolute path of every program a provider's connector starts.

A manifest names its programs by bare name in ``requires``. The core finds each one in its
trusted tool folders when the owner lists providers, or takes it from an explicit install, and
records the canonical path, file identity and origin. Nothing is looked up on ``PATH`` at run
time: the connector receives only recorded paths, and each record is checked again at every use.
A record that fails its check at a start is left out until the owner next lists providers,
which detects the program again.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from macpd.store.kernel import Store
from macpd.store.wire import utc_now

from .manifests import _executable

# Where a record came from: the owner's provider listing found it, or an explicit install gave it.
DETECTED = "detected"
INSTALLED = "installed"


def program_names(manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """The bare names of the programs the provider declares, binary first, without repeats."""
    requires = manifest["requires"]
    names = [requires["binary"]] if "binary" in requires else []
    names.extend(requires.get("programs", ()))
    return tuple(dict.fromkeys(names))


def _identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _valid(path: Path, identity: str | None) -> str | None:
    """The file identity of a program the service may start, or None.

    The path must be absolute and canonical (no link, no ``..``), name a regular file the
    service user can execute, be owned by the service user or root, be writable by neither
    group nor others, sit in a folder with the same owner and write rules, and, when
    ``identity`` is given, still be the same file.
    """
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            return None
        info = os.stat(path, follow_symlinks=False)
        folder = os.stat(path.parent)
    except (OSError, RuntimeError, ValueError):
        return None
    current = _identity(info)
    owners = {0, os.geteuid()}
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid not in owners
        or info.st_mode & 0o022
        or folder.st_uid not in owners
        or folder.st_mode & 0o022
        or not os.access(path, os.X_OK)
        or (identity is not None and identity != current)
    ):
        return None
    return current


def detect_programs(
    manifest: Mapping[str, Any], tool_dirs: tuple[Path, ...], home: Path | None
) -> dict[str, tuple[Path, str]]:
    """Find the provider's programs in the trusted tool folders without running them.

    Each name takes the first folder, in order, whose program passes every check.
    """
    found: dict[str, tuple[Path, str]] = {}
    for name in program_names(manifest):
        for directory in tool_dirs:
            path = _executable(name, (directory,), home)
            identity = None if path is None else _valid(path, None)
            if path is not None and identity is not None:
                found[name] = (path, identity)
                break
    return found


def _replace(store: Store, provider_id: str, programs: Mapping[str, tuple[Path, str, str]]) -> None:
    """Make the provider's records exactly these. An unchanged record keeps its time.

    The caller holds a store write.
    """
    names = sorted(programs)
    marks = ", ".join("?" for _ in names)
    store.run(
        f"DELETE FROM provider_programs WHERE provider = ? AND name NOT IN ({marks})",
        provider_id,
        *names,
    )
    recorded = utc_now()
    for name in names:
        path, identity, origin = programs[name]
        store.run(
            """INSERT INTO provider_programs (provider, name, path, identity, origin, recorded)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(provider, name) DO UPDATE SET
                   path = excluded.path, identity = excluded.identity,
                   origin = excluded.origin, recorded = excluded.recorded
               WHERE path != excluded.path OR identity != excluded.identity
                   OR origin != excluded.origin""",
            provider_id,
            name,
            str(path),
            identity,
            origin,
            recorded,
        )


def record_programs(
    store: Store, manifest: Mapping[str, Any], programs: Mapping[str, Path]
) -> dict[str, Path]:
    """Record exactly these program paths for the provider, as an explicit install does.

    Every entry must name a program the manifest declares and pass the same checks as a
    detected program. On any failure nothing is recorded.
    """
    declared = set(program_names(manifest))
    checked: dict[str, tuple[Path, str, str]] = {}
    for name, path in programs.items():
        identity = _valid(path, None) if name in declared else None
        if identity is None:
            raise ValueError("Invalid provider program")
        checked[name] = (path, identity, INSTALLED)
    with store.condition, store.write():
        _replace(store, manifest["id"], checked)
    return {name: path for name, (path, _, _) in checked.items()}


def refresh_programs(
    store: Store,
    manifests: Iterable[Mapping[str, Any]],
    tool_dirs: tuple[Path, ...],
    home: Path | None,
) -> None:
    """Keep each provider's valid explicit installs and take everything else from detection.

    An explicit install stays pinned while it passes its checks. A detected record always
    follows what detection finds now, so a link an installer moved to a newer version replaces
    it even when the old file remains, and a program detection no longer finds loses its
    record. The caller holds the store condition.
    """
    found: dict[str, dict[str, tuple[Path, str, str]]] = {}
    for manifest in manifests:
        rows = store.rows(
            "SELECT name, path, identity, origin FROM provider_programs WHERE provider = ?",
            manifest["id"],
        )
        kept = {
            row["name"]: (Path(row["path"]), row["identity"], INSTALLED)
            for row in rows
            if row["origin"] == INSTALLED
            and row["name"] in program_names(manifest)
            and _valid(Path(row["path"]), row["identity"]) is not None
        }
        detected = {
            name: (path, identity, DETECTED)
            for name, (path, identity) in detect_programs(manifest, tool_dirs, home).items()
        }
        found[manifest["id"]] = {**detected, **kept}
    with store.write():
        for provider_id, programs in found.items():
            _replace(store, provider_id, programs)


def recorded_programs(
    store: Store, manifest: Mapping[str, Any], *, dropped: Callable[[str], None] | None = None
) -> dict[str, Path]:
    """The provider's recorded programs that are still declared, unchanged and safe to start.

    ``dropped`` hears the name of each record left out, never its path.
    """
    with store.condition:
        rows = store.rows(
            "SELECT name, path, identity FROM provider_programs WHERE provider = ?",
            manifest["id"],
        )
    declared = set(program_names(manifest))
    programs: dict[str, Path] = {}
    for row in rows:
        path = Path(row["path"])
        if row["name"] in declared and _valid(path, row["identity"]) is not None:
            programs[row["name"]] = path
        elif dropped is not None:
            dropped(row["name"])
    return programs
