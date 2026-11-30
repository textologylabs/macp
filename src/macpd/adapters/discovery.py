"""Read adapter package metadata without loading adapters or opening conversations."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_LIMIT = 64 * 1024
REQUIRED = frozenset({"register", "collect", "receipt", "reply"})
CAPABILITIES = REQUIRED | {"subscription", "idle-activation", "turn-lookup", "resumable-stream"}
_IDENTIFIER = r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*"
_VERSION = (
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_ENTRYPOINT = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*"


@dataclass(frozen=True)
class AdapterManifest:
    adapter_id: str
    version: str
    host_kind: str
    wire: tuple[tuple[int, int, int], ...]
    entrypoint: str
    capabilities: frozenset[str]

    def supports(self, major: int, minor: int) -> bool:
        return any(kind == major and start <= minor <= end for kind, start, end in self.wire)


@dataclass(frozen=True)
class Discovery:
    package: Path
    manifest: AdapterManifest | None
    state: str


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate manifest field")
    return result


def _text(value: object, pattern: str, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and bool(re.fullmatch(pattern, value))


def _parse(raw: bytes) -> AdapterManifest:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    except (ValueError, RecursionError) as error:
        raise ValueError("Invalid manifest JSON") from error
    if not isinstance(data, dict) or set(data) != {
        "manifestVersion",
        "id",
        "version",
        "hostKind",
        "wire",
        "entrypoint",
        "capabilities",
    }:
        raise ValueError("Invalid manifest fields")
    if (
        type(data["manifestVersion"]) is not int
        or data["manifestVersion"] != 1
        or not _text(data["id"], _IDENTIFIER, 64)
        or not _text(data["hostKind"], _IDENTIFIER, 64)
        or not _text(data["version"], _VERSION, 64)
        or not _text(data["entrypoint"], _ENTRYPOINT, 256)
    ):
        raise ValueError("Invalid manifest metadata")
    channels = data["wire"]
    if not isinstance(channels, list) or not 1 <= len(channels) <= 16:
        raise ValueError("Invalid manifest wire ranges")
    ranges: dict[int, tuple[int, int]] = {}
    for channel in channels:
        if not isinstance(channel, dict) or set(channel) != {"major", "minMinor", "maxMinor"}:
            raise ValueError("Invalid manifest wire range")
        major, start, end = (channel[key] for key in ("major", "minMinor", "maxMinor"))
        if (
            any(type(value) is not int for value in (major, start, end))
            or not 1 <= major <= 65535
            or not 0 <= start <= end <= 65535
            or major in ranges
        ):
            raise ValueError("Invalid manifest wire range")
        ranges[major] = (start, end)
    caps = data["capabilities"]
    if not isinstance(caps, list) or any(not isinstance(cap, str) for cap in caps):
        raise ValueError("Invalid manifest capabilities")
    capabilities = frozenset(caps)
    if not REQUIRED <= capabilities <= CAPABILITIES or len(capabilities) != len(caps):
        raise ValueError("Invalid manifest capabilities")
    return AdapterManifest(
        data["id"],
        data["version"],
        data["hostKind"],
        tuple((key, *extent) for key, extent in ranges.items()),
        data["entrypoint"],
        capabilities,
    )


def inspect_manifest(package: Path) -> AdapterManifest:
    """Inspect an unpacked candidate. Integrity and approval are activation prerequisites."""
    root = package.resolve(strict=True)
    fd = os.open(root / "adapter-manifest.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Manifest must be a regular file")
        raw = handle.read(MANIFEST_LIMIT + 1)
    if len(raw) > MANIFEST_LIMIT:
        raise ValueError("Manifest exceeds the byte limit")
    manifest = _parse(raw)
    entry = root / manifest.entrypoint
    if entry.resolve(strict=True) != entry or not entry.is_file():
        raise ValueError("Entrypoint must be a canonical packaged file")
    return manifest


def discover(
    packages: tuple[Path, ...],
    installation_evidence: dict[str, tuple[Path, ...]],
    *,
    wire: tuple[int, int] = (3, 0),
) -> tuple[Discovery, ...]:
    """Inspect at most 64 selected packages and 16 literal local paths per package."""
    if len(packages) > 64:
        raise ValueError("Too many discovery candidates")
    results = []
    for package in packages:
        try:
            manifest = inspect_manifest(package)
        except (OSError, RuntimeError, ValueError):
            results.append(Discovery(package, None, "invalid"))
            continue
        if not manifest.supports(*wire):
            results.append(Discovery(package, manifest, "incompatible"))
            continue
        probes = installation_evidence.get(manifest.adapter_id, ())
        if len(probes) > 16 or any(not probe.is_absolute() for probe in probes):
            raise ValueError("Expected up to 16 literal absolute installation paths")
        detected = any(probe.is_file() or probe.is_dir() for probe in probes)
        results.append(Discovery(package, manifest, "detected" if detected else "available"))
    return tuple(results)
