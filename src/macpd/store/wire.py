"""Shared v3 encoding primitives and safe API errors."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

MAX_INTEGER = 9_007_199_254_740_991
MAX_BODY = 256 * 1024
MAX_PAGE = 1024 * 1024
WIRE_VERSIONS = [{"major": 3, "minMinor": 0, "maxMinor": 0}]
CAPABILITIES = frozenset(("events", "seen-receipts", "guided-conversation"))
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class WireError(Exception):
    def __init__(self, status: int, code: str, message: str, **details: Any):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def invalid() -> WireError:
    return WireError(400, "invalid_request", "The request is invalid.")


def cursor_error() -> WireError:
    return WireError(400, "invalid_cursor", "The cursor is outside this stream.")


def missing() -> WireError:
    return WireError(404, "not_found", "The resource is unavailable.")


def forbidden() -> WireError:
    return WireError(403, "forbidden", "The operation is outside your permissions.")


def unsupported() -> WireError:
    return WireError(409, "unsupported_capability", "The operation requires a capability.")


def unauthorized() -> WireError:
    return WireError(401, "unauthorized", "A current credential and session are required.")


def stale(revision: int) -> WireError:
    return WireError(409, "stale_version", "The resource has changed.", currentVersion=revision)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def encode(value: Any, *, sort_keys: bool = False) -> bytes:
    # All request property names are ASCII, and numbers are bounded integers.
    # Therefore this encoder has the RFC 8785 representation for validated objects.
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys, allow_nan=False
    ).encode("utf-8")


def identifier(value: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise invalid()
    return value


def number(value: str, *, minimum: int = 0, maximum: int = MAX_INTEGER) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise invalid()
    digits = value.lstrip("0") or "0"
    if len(digits) > 16:
        raise invalid()
    result = int(digits)
    if not minimum <= result <= maximum:
        raise invalid()
    return result
