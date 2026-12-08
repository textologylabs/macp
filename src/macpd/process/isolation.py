"""The platform seam for running programs under process isolation."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from .programs import Command

_LOG = logging.getLogger(__name__)


def minimal_environment(scratch: Path) -> dict[str, str]:
    """The least environment a program needs. Its temporary folder is its scratch.

    This is the POSIX form (macOS and Linux). Other platforms belong to the
    isolation task, together with the isolation mechanism itself.
    """
    import pwd

    user = pwd.getpwuid(os.geteuid())
    return {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(scratch),
    }


class Isolation(Protocol):
    def isolate(self, command: Command, environment: Mapping[str, str], scratch: Path) -> Command:
        """Return the command that runs `command` isolated to its scratch folder."""
        ...


class Unisolated:
    """Run programs unchanged, warning once that no isolation applies."""

    def __init__(self, platform: str) -> None:
        self.platform = platform
        self._warned = False

    def isolate(self, command: Command, environment: Mapping[str, str], scratch: Path) -> Command:
        if not self._warned:
            self._warned = True
            _LOG.warning(
                "Programs run without process isolation on %s; the mechanism is not chosen yet.",
                self.platform,
            )
        return command


class MacOSIsolation(Unisolated):
    """Placeholder until the macOS isolation mechanism is chosen."""

    def __init__(self) -> None:
        super().__init__("darwin")


def platform_isolation(platform: str = sys.platform) -> Isolation:
    if platform == "darwin":
        return MacOSIsolation()
    return Unisolated(platform)
