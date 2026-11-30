"""Preview and edit an explicitly selected managed block without rewriting user content."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import secrets
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .runtime import AdapterDenied, HostIdentity, HostVerifier

_LIMIT = 1024 * 1024
_MARKER = b"<!-- MACP MANAGED"
_END = b"<!-- /MACP MANAGED -->\n"
_HEADER = re.compile(
    rb"<!-- MACP MANAGED ([A-Za-z0-9_.-]{1,64}) ([0-9a-f]{64}) (new|pad|append) -->\n"
)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _diff(before: bytes, after: bytes, start: str, end: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.decode("utf-8").splitlines(keepends=True),
            after.decode("utf-8").splitlines(keepends=True),
            start,
            end,
        )
    )


@dataclass(frozen=True)
class ManagedBrief:
    revision: str
    content: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", self.revision):
            raise ValueError("Invalid managed revision")
        if _MARKER in self.body or _END.rstrip() in self.body or len(self.body) > _LIMIT // 2:
            raise ValueError("Invalid managed content")

    @property
    def body(self) -> bytes:
        return (self.content.rstrip("\n") + "\n").encode("utf-8")


@dataclass(frozen=True)
class SteeringPreview:
    preview_id: str
    identity: HostIdentity
    path: Path
    scope: str
    version_control_exposure: str
    reload_instructions: str
    diff: str
    action: Literal["write", "remove", "unchanged", "manual"]
    recovery_diffs: tuple[str, str] | None = None
    _before: bytes | None = field(default=None, repr=False)
    _after: bytes | None = field(default=None, repr=False)
    _mode: int = field(default=0o600, repr=False)
    _brief: ManagedBrief | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ReloadChallenge:
    challenge_id: str
    identity: HostIdentity
    revision: str
    content_hash: str
    nonce: str = field(repr=False)
    expires_at: float

    @property
    def expected_value(self) -> str:
        return f"{self.revision}:{self.content_hash}:{self.nonce}"


def _snapshot(path: Path) -> tuple[bytes | None, int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, 0o600
    with os.fdopen(fd, "rb") as handle:
        status = os.fstat(handle.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid() or status.st_nlink != 1:
            raise PermissionError("Unsafe steering target")
        mode = stat.S_IMODE(status.st_mode)
        raw = handle.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("Steering target exceeds the byte limit")
    raw.decode("utf-8")
    return raw, mode


def _managed(raw: bytes) -> tuple[int, int, str, bytes, str, bool] | None:
    start = raw.find(_MARKER)
    if start < 0:
        if _END.rstrip() in raw:
            raise ValueError("Unmatched steering delimiter")
        return None
    header = _HEADER.match(raw, start)
    if header is None or (start > 0 and raw[start - 1 : start] != b"\n"):
        raise ValueError("Invalid steering header")
    finish = raw.find(_END, header.end())
    if (
        finish < 0
        or raw.count(_MARKER) != 1
        or raw.count(_END.rstrip()) != 1
        or raw[finish - 1 : finish] != b"\n"
    ):
        raise ValueError("Unmatched or repeated steering delimiters")
    revision, digest, style = (value.decode("ascii") for value in header.groups())
    if style == "pad" and start == 0:
        raise ValueError("Managed padding is missing")
    observed = raw[header.end() : finish]
    return start, finish + len(_END), revision, observed, style, _hash(observed) == digest


class SteeringManager:
    """Compose with a trusted user approval surface and an exact-session reload verifier."""

    def __init__(
        self,
        workspace: Path,
        approve: Callable[[SteeringPreview], bool],
        verifier: HostVerifier,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._workspace = workspace.resolve(strict=True)
        self._approve = approve
        self._verifier = verifier
        self._clock = clock
        self._previews: dict[str, SteeringPreview] = {}
        self._reloads: dict[str, tuple[ReloadChallenge, SteeringPreview]] = {}

    def preview(
        self,
        identity: HostIdentity,
        relative_path: str,
        brief: ManagedBrief | None,
        *,
        previous: ManagedBrief | None = None,
        scope: str,
        version_control_exposure: str,
        reload_instructions: str,
    ) -> SteeringPreview:
        """Select a target and produce the exact diff, before asking the user to approve."""
        relative = Path(relative_path)
        path = self._workspace / relative
        if (
            relative.is_absolute()
            or not relative.parts
            or ".." in relative.parts
            or path.resolve() != path
        ):
            raise ValueError("Expected a canonical steering path inside the selected workspace")
        if not scope or not version_control_exposure or not reload_instructions:
            raise ValueError("Steering scope, disclosure and reload instructions are required")
        before, mode = _snapshot(path)
        after = before
        action: Literal["write", "remove", "unchanged", "manual"] = "unchanged"
        recovery = None
        raw = before or b""
        try:
            block = _managed(raw)
        except ValueError:
            block = None
            action = "manual"
        if block:
            start, end, revision, observed, style, intact = block
            if not intact or (
                previous is not None
                and (revision != previous.revision or observed != previous.body)
            ):
                action = "manual"
                if previous is not None:
                    recovery = (
                        _diff(
                            previous.body,
                            observed,
                            "previous managed block",
                            "current managed block",
                        ),
                        _diff(
                            previous.body,
                            brief.body if brief else b"",
                            "previous managed block",
                            "proposed managed block",
                        ),
                    )
            elif brief is None:
                if style == "pad":
                    start -= 1
                after = raw[:start] + raw[end:]
                if not after and style == "new":
                    after = None
            else:
                after = raw[:start] + self._render(brief, style) + raw[end:]
        elif action != "manual":
            if previous is not None:
                action = "manual"
            elif brief is not None:
                style = "new" if before is None else "append"
                if raw and not raw.endswith(b"\n"):
                    style = "pad"
                after = raw + (b"\n" if style == "pad" else b"") + self._render(brief, style)
        if action != "manual" and before != after:
            action = "remove" if after is None else "write"
        result = SteeringPreview(
            secrets.token_urlsafe(24),
            identity,
            path,
            scope,
            version_control_exposure,
            reload_instructions,
            _diff(raw, after or b"", "current", "proposed"),
            action,
            recovery,
            before,
            after,
            mode,
            brief,
        )
        if action != "manual":
            self._previews[result.preview_id] = result
        return result

    @staticmethod
    def _render(brief: ManagedBrief, style: str) -> bytes:
        return (
            f"<!-- MACP MANAGED {brief.revision} {_hash(brief.body)} {style} -->\n".encode("ascii")
            + brief.body
            + _END
        )

    def apply(self, preview: SteeringPreview) -> ReloadChallenge | None:
        """Apply this exact approved preview and issue a native reload challenge for installs."""
        original = self._previews.pop(preview.preview_id, None)
        if (
            original is not preview
            or preview.action not in {"write", "remove"}
            or not self._approve(original)
        ):
            raise AdapterDenied("Explicit approval of the original steering preview is required")
        expected = (preview._before, preview._mode)
        self._assert_current(preview.path, expected)
        if preview._before is not None and not preview._mode & stat.S_IWUSR:
            raise PermissionError("Steering target is read-only")
        if preview._after is None:
            preview.path.unlink()
            self._sync_directory(preview.path.parent)
            return None

        preview.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        fd, name = tempfile.mkstemp(prefix=".macp-steering-", dir=preview.path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), preview._mode)
                handle.write(preview._after)
                handle.flush()
                os.fsync(handle.fileno())
            self._assert_current(preview.path, expected)
            os.replace(name, preview.path)
            self._sync_directory(preview.path.parent)
        finally:
            Path(name).unlink(missing_ok=True)
        return self._issue_reload(preview) if preview._brief else None

    def _assert_current(self, path: Path, expected: tuple[bytes | None, int]) -> None:
        if path.resolve() != path or _snapshot(path) != expected:
            raise AdapterDenied("Steering changed after preview. Preview the current file again.")

    @staticmethod
    def _sync_directory(path: Path) -> None:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _issue_reload(self, preview: SteeringPreview) -> ReloadChallenge:
        brief = preview._brief
        assert brief is not None
        now = self._clock()
        for key, (existing, _) in list(self._reloads.items()):
            if existing.expires_at <= now:
                del self._reloads[key]
        challenge = ReloadChallenge(
            secrets.token_urlsafe(24),
            preview.identity,
            brief.revision,
            _hash(brief.body),
            secrets.token_urlsafe(32),
            now + 300,
        )
        self._reloads[challenge.challenge_id] = (challenge, preview)
        return challenge

    def retry_reload(self, preview: SteeringPreview) -> ReloadChallenge:
        """Prepare a fresh probe after decline, expiry or a process restart.

        The caller authorizes any actual host reload or potentially billable probe.
        """
        if (
            self._previews.pop(preview.preview_id, None) is not preview
            or preview.action != "unchanged"
            or preview._brief is None
            or not self._approve(preview)
        ):
            raise AdapterDenied("A current preview of the installed brief is required")
        self._assert_current(preview.path, (preview._before, preview._mode))
        return self._issue_reload(preview)

    def confirm_reload(self, challenge_id: str, proof: bytes) -> bool:
        current = self._reloads.get(challenge_id)
        if current is None or self._clock() >= current[0].expires_at:
            raise AdapterDenied("Live steering reload challenge required")
        challenge, preview = current
        observation = self._verifier(proof)
        if (
            observation is None
            or not observation.connected
            or not observation.attribution
            or observation.identity != challenge.identity
            or observation.purpose != "reload"
            or observation.subject != challenge_id
            or observation.value != challenge.expected_value
        ):
            raise AdapterDenied("Native reload evidence did not match the exact session and brief")
        self._assert_current(preview.path, (preview._after, preview._mode))
        if self._clock() >= challenge.expires_at or self._reloads.pop(challenge_id, None) is None:
            raise AdapterDenied("Reload challenge expired or was already consumed")
        return True

    def decline_reload(self, challenge_id: str) -> None:
        self._reloads.pop(challenge_id, None)
