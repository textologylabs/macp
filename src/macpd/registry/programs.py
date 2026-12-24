"""Install-time program records: the absolute path of every program a provider's connector starts.

A manifest names its programs by bare name in ``requires``. The core finds each one in its
trusted tool folders when the owner lists providers, or takes it from an explicit install, and
records the canonical path, file identity and origin. Nothing is looked up on ``PATH`` at run
time: the connector receives only recorded paths, and each record is checked again at every use.
A record that fails its check at a start is left out until the owner next lists providers,
which detects the program again. A record whose file has changed is detected again at once.

A file's identity is evidence that survives a restart: its inode, size, modification time and
owner. The volume's device number is left out, because macOS can renumber a volume at a
restart. Records written before this hold ``<device>:<inode>``; they still name their file
when the inode matches, and are re-recorded with the full identity on first use.
"""

from __future__ import annotations

import grp
import os
import pwd
import re
import stat
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from macpd.store.kernel import Store
from macpd.store.wire import utc_now

from .manifests import _versioned_install

# Where a record came from: the owner's provider listing found it, or an explicit install gave it.
DETECTED = "detected"
INSTALLED = "installed"

# The identity an earlier version recorded: device number and inode.
_EARLIER_IDENTITY = re.compile(r"[0-9]+:([0-9]+)")

# Package-manager trees under a ``<prefix>/bin`` folder's prefix that its links may point into:
# npm global packages, and Homebrew formulae and casks.
_MANAGED_TREES = ("lib/node_modules", "Cellar", "Caskroom")


def program_names(manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """The bare names of the programs the provider declares, binary first, without repeats."""
    requires = manifest["requires"]
    names = [requires["binary"]] if "binary" in requires else []
    names.extend(requires.get("programs", ()))
    return tuple(dict.fromkeys(names))


def _identity(info: os.stat_result) -> str:
    return f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_uid}:{info.st_gid}"


def _same_file(identity: str, info: os.stat_result) -> bool:
    """Whether a recorded identity still names this file.

    An identity in the earlier format is compared by inode alone: its device number may have
    changed at a restart, and the canonical path already names the volume.
    """
    if identity == _identity(info):
        return True
    earlier = _EARLIER_IDENTITY.fullmatch(identity)
    return earlier is not None and int(earlier[1]) == info.st_ino


def _sole_member(gid: int) -> bool:
    """Whether no account but the service user, and root, belongs to the group.

    Members come from the group database: the group's member list and every account whose
    primary group it is.
    """
    try:
        user = pwd.getpwuid(os.geteuid()).pw_name
        members = set(grp.getgrgid(gid).gr_mem)
        members.update(entry.pw_name for entry in pwd.getpwall() if entry.pw_gid == gid)
    except (KeyError, OSError):
        return False
    members.discard("root")
    return members <= {user}


def check_program(path: Path, identity: str | None = None) -> tuple[str | None, str | None]:
    """The file identity of a program the service may start, or the fixed reason it may not.

    The path must be absolute and canonical (no link, no ``..``) and name a regular file the
    service user can execute, owned by the service user or root and writable by neither group
    nor others. Its folder must be owned by the service user or root and not writable by
    others; a group-writable folder is accepted only when the service user is the group's
    only member other than root. When ``identity`` is given, it must still be the same file.
    The identity returned is always in the current format. Exactly one of the two results is
    None, and a reason never names the path.
    """
    if not path.is_absolute():
        return None, "not-absolute"
    try:
        if path.resolve(strict=True) != path:
            return None, "not-canonical"
        info = os.stat(path, follow_symlinks=False)
        folder = os.stat(path.parent)
    except (OSError, RuntimeError, ValueError):
        return None, "not-found"
    owners = {0, os.geteuid()}
    current = _identity(info)
    if not stat.S_ISREG(info.st_mode):
        return None, "not-regular"
    if not os.access(path, os.X_OK):
        return None, "not-executable"
    if info.st_uid not in owners:
        return None, "file-owner"
    if info.st_mode & 0o022:
        return None, "file-writable"
    if folder.st_uid not in owners:
        return None, "folder-owner"
    if folder.st_mode & 0o002:
        return None, "folder-writable"
    if folder.st_mode & 0o020 and not _sole_member(folder.st_gid):
        return None, "folder-shared-group"
    if identity is not None and not _same_file(identity, info):
        return None, "changed"
    return current, None


def _valid(path: Path, identity: str | None) -> str | None:
    """The file identity of a program the service may start, or None."""
    return check_program(path, identity)[0]


def _installed(name: str, directory: Path, home: Path | None) -> Path | None:
    """The canonical file that ``directory / name`` installs, or None.

    Accepted: a plain file in the folder, a native installer's link to a versioned path under
    home, or, when the folder is a ``<prefix>/bin``, a link into that prefix's npm global
    packages or Homebrew formulae and casks. Only the target is ever recorded.
    """
    try:
        root = directory.resolve(strict=True)
        target = (root / name).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    managed = root.name == "bin" and any(
        target.is_relative_to(root.parent / tree) for tree in _MANAGED_TREES
    )
    if target == root / name or _versioned_install(target, home) or managed:
        return target
    return None


def detect_programs(
    manifest: Mapping[str, Any], tool_dirs: tuple[Path, ...], home: Path | None
) -> dict[str, tuple[Path, str]]:
    """Find the provider's programs in the trusted tool folders without running them.

    Each name takes the first folder, in order, whose program passes every check.
    """
    found: dict[str, tuple[Path, str]] = {}
    for name in program_names(manifest):
        for directory in tool_dirs:
            path = _installed(name, directory, home)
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
    detected program. On any failure nothing is recorded, and the error gives the fixed
    reason, never the path.
    """
    declared = set(program_names(manifest))
    checked: dict[str, tuple[Path, str, str]] = {}
    for name, path in programs.items():
        identity, reason = check_program(path) if name in declared else (None, "undeclared")
        if identity is None:
            raise ValueError(f"Invalid provider program: {reason}")
        checked[name] = (path, identity, INSTALLED)
    with store.condition, store.write():
        _replace(store, manifest["id"], checked)
    return {name: path for name, (path, _, _) in checked.items()}


def _found(
    store: Store, manifest: Mapping[str, Any], tool_dirs: tuple[Path, ...], home: Path | None
) -> dict[str, tuple[Path, str, str]]:
    """The provider's valid explicit installs over what detection finds now.
    The caller holds the store condition.
    """
    rows = store.rows(
        "SELECT name, path, identity, origin FROM provider_programs WHERE provider = ?",
        manifest["id"],
    )
    # A kept install takes its identity in the current format.
    kept = {
        row["name"]: (Path(row["path"]), identity, INSTALLED)
        for row in rows
        if row["origin"] == INSTALLED
        and row["name"] in program_names(manifest)
        and (identity := _valid(Path(row["path"]), row["identity"])) is not None
    }
    detected = {
        name: (path, identity, DETECTED)
        for name, (path, identity) in detect_programs(manifest, tool_dirs, home).items()
    }
    return {**detected, **kept}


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
    found = {manifest["id"]: _found(store, manifest, tool_dirs, home) for manifest in manifests}
    with store.write():
        for provider_id, programs in found.items():
            _replace(store, provider_id, programs)


def redetect_programs(
    store: Store,
    manifest: Mapping[str, Any],
    changed: Iterable[str],
    tool_dirs: tuple[Path, ...],
    home: Path | None,
) -> bool:
    """Detect the provider's programs again, as an owner listing does, after the named
    records were found changed. Whether every changed program passed detection again.
    The records are replaced only when it did. Otherwise nothing is written, so the changed
    records stay and every later start reports them the same way. The caller holds the store
    condition.
    """
    programs = _found(store, manifest, tool_dirs, home)
    if not set(changed) <= programs.keys():
        return False
    with store.write():
        _replace(store, manifest["id"], programs)
    return True


def recorded_programs(
    store: Store,
    manifest: Mapping[str, Any],
    *,
    dropped: Callable[[str, str], None] | None = None,
    upgrade: bool = False,
) -> dict[str, Path]:
    """The provider's recorded programs that are still declared, unchanged and safe to start.

    ``dropped`` hears the name and fixed reason of each record left out, never its path; a
    record whose file has changed is dropped as ``changed``. With ``upgrade``, a record in the
    earlier identity format that still names its file is re-recorded with the current one.
    """
    with store.condition:
        rows = store.rows(
            "SELECT name, path, identity FROM provider_programs WHERE provider = ?",
            manifest["id"],
        )
    declared = set(program_names(manifest))
    programs: dict[str, Path] = {}
    earlier: list[tuple[str, str, str, str]] = []
    for row in rows:
        path = Path(row["path"])
        identity, reason = (
            check_program(path, row["identity"])
            if row["name"] in declared
            else (None, "undeclared")
        )
        if identity is not None:
            programs[row["name"]] = path
            if identity != row["identity"]:
                earlier.append((identity, row["name"], row["path"], row["identity"]))
        elif dropped is not None:
            dropped(row["name"], reason or "undeclared")
    if upgrade and earlier:
        recorded = utc_now()
        with store.condition, store.write():
            for identity, name, stored, previous in earlier:
                # Only a record nothing else has replaced in the meantime.
                store.run(
                    """UPDATE provider_programs SET identity = ?, recorded = ?
                       WHERE provider = ? AND name = ? AND path = ? AND identity = ?""",
                    identity,
                    recorded,
                    manifest["id"],
                    name,
                    stored,
                    previous,
                )
    return programs
