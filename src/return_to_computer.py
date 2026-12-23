"""Detect a return-to-computer from a long gap between interaction events."""
from __future__ import annotations

from typing import Optional


class ReturnToComputerDetector:
    """Fire once when an interaction event arrives after `idle_seconds` of silence."""

    def __init__(self, idle_seconds: float, *, started_at: float) -> None:
        if idle_seconds <= 0:
            raise ValueError("idle_seconds must be > 0")
        self.idle_seconds = float(idle_seconds)
        self._last_event_at = float(started_at)
        self.last_gap_seconds = 0.0

    def observe(self, event_time: float) -> bool:
        """Record `event_time` and return True only on the idle-gap transition."""
        now = float(event_time)
        gap = now - self._last_event_at
        self._last_event_at = now
        self.last_gap_seconds = max(0.0, gap)
        return gap >= self.idle_seconds

    @property
    def last_event_at(self) -> Optional[float]:
        return self._last_event_at
