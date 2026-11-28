"""Read stable 1.x ownership and collect its migration evidence."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from macp.project_store import (
    ADDRESS,
    ID,
    KEY,
    ProjectError,
    fields,
    load,
    match,
    natural,
    object_value,
)

_SEAT = r"[A-Z0-9]{1,8}"
_UTC = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?Z"
_OWNER = re.compile(
    rf"owner: (claude|codex) · switch ([0-9]+)(?: · coordinator ({_SEAT}))? · since ({_UTC})\n?"
)


def _archive_tree(root: Path, directory: Path, files: dict[str, bytes]) -> None:
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ProjectError(f"unsafe legacy evidence directory: {directory.relative_to(root)}")
    if not directory.is_dir():
        return
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith("."):
            continue  # Ignore unpublished staging directories and temporary files.
        name = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            raise ProjectError(f"symlinked legacy evidence: {name}")
        if entry.is_dir():
            _archive_tree(root, entry, files)
        elif entry.is_file():
            files[name] = entry.read_bytes()
        else:
            raise ProjectError(f"expected regular legacy evidence: {name}")


def _verify_control(files: dict[str, bytes], owner: str, number: int) -> None:
    name = "switches/control.json"
    if name not in files:
        return
    try:
        data = load(files[name])
        fields(
            data,
            {"revision", "high_water", "current", "seat", "last_intent", "last_id", "last_actor"},
        )
        current = None if data["current"] is None else natural(data["current"])
        if (
            natural(data["revision"]) == 0
            or natural(data["high_water"]) < number
            or data["seat"] != files["seat"].decode("utf-8")
            or (current is not None and current != number)
        ):
            raise ProjectError("inconsistent committed ownership")
        match(data["last_intent"], KEY)
        match(data["last_id"], ID)
        actor = object_value(data["last_actor"])
        fields(actor, {"address", "seat", "generation"})
        match(actor["address"], ADDRESS)
        match(actor["seat"], _SEAT)
        match(actor["generation"], KEY)
        if current is not None:
            manifest_name = f"switches/{current}/manifest.json"
            if manifest_name not in files:
                raise ProjectError(f"missing {manifest_name}")
            manifest = load(files[manifest_name])
            if natural(manifest.get("number")) != current or manifest.get("incoming") != owner:
                raise ProjectError(f"ownership disagrees with {manifest_name}")
    except ProjectError as error:
        raise ProjectError(f"legacy {name}: {error}") from error


def legacy_snapshot(root: Path) -> tuple[str, dict[str, bytes]]:
    """Capture a stable legacy owner's authority and exact retained evidence."""
    if root.is_symlink() or not root.is_dir():
        raise ProjectError("unsafe legacy runtime directory")
    seat_path = root / "seat"
    if seat_path.is_symlink() or not seat_path.is_file():
        raise ProjectError("migration requires a regular legacy seat file")
    seat = seat_path.read_bytes()
    parsed = _OWNER.fullmatch(seat.decode("utf-8"))
    if parsed is None:
        raise ProjectError("legacy seat must show a stable owner before migration")
    owner, raw_number, _, since = parsed.groups()
    try:
        datetime.fromisoformat(since[:-1] + "+00:00")
    except ValueError as error:
        raise ProjectError("legacy owner line has an invalid UTC timestamp") from error

    pending = root / "switches" / "pending"
    if pending.is_symlink() or pending.exists():
        raise ProjectError("legacy switch transaction pending; reconcile it before migration")
    files = {"seat": seat}
    roster = root / "roster"
    if roster.is_symlink() or (roster.exists() and not roster.is_file()):
        raise ProjectError("unsafe legacy roster")
    if roster.is_file():
        files["roster"] = roster.read_bytes()
    for directory in ("handover", "switches", "activity", "archive"):
        _archive_tree(root, root / directory, files)
    _verify_control(files, owner, int(raw_number))
    return owner, files
