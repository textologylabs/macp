"""Bounds for provider and connector programs."""

from __future__ import annotations

from dataclasses import dataclass, fields
from math import isfinite


@dataclass(frozen=True)
class ProcessLimits:
    """Timeouts in seconds and the largest message in bytes, excluding its newline."""

    request_timeout: float = 30.0
    initialize_timeout: float = 10.0
    shutdown_timeout: float = 5.0
    idle_timeout: float = 300.0
    restart_backoff: float = 5.0
    max_message: int = 4 * 1024 * 1024

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Process limit {field.name} must be a number.")
            if not isfinite(value) or value <= 0:
                raise ValueError(f"Process limit {field.name} must be positive and finite.")
        if not isinstance(self.max_message, int):
            raise ValueError("Process limit max_message must be a whole number of bytes.")
