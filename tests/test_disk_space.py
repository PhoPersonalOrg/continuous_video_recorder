"""Unit tests for low-disk warnings and runtime finalize guards."""
from __future__ import annotations

from pathlib import Path

from src.disk_space import DiskSpaceMonitor, volume_key
from src.runtime_guards import RuntimeGuards


_GB = 1024 ** 3


def _usage(free_gb: float):
    free = int(free_gb * _GB)
    total = 100 * _GB
    used = max(0, total - free)
    return (total, used, free)


def test_disk_warning_threshold_and_volume_dedupe(tmp_path: Path):
    monitor = DiskSpaceMonitor(
        threshold_gb=20,
        disk_usage=lambda _p: _usage(12.5),
        check_interval_s=60,
        remind_interval_s=900,
    )
    first = monitor.check([tmp_path / "desktop", tmp_path / "debut"], now=100.0, force=True)
    assert len(first) == 1
    assert first[0].free_gb == 12.5
    assert "Recording will continue" in first[0].message()
    assert monitor.active_warnings

    suppressed = monitor.check([tmp_path / "desktop"], now=120.0)
    assert suppressed == []

    reminded = monitor.check([tmp_path / "desktop"], now=100.0 + 901.0, force=True)
    assert len(reminded) == 1


def test_disk_warning_clears_after_recovery(tmp_path: Path):
    free = {"gb": 10.0}
    monitor = DiskSpaceMonitor(
        threshold_gb=20,
        disk_usage=lambda _p: _usage(free["gb"]),
    )
    assert monitor.check([tmp_path], now=1.0, force=True)
    free["gb"] = 40.0
    assert monitor.check([tmp_path], now=2.0, force=True) == []
    assert monitor.active_warnings == []


def test_volume_key_uses_drive_letter():
    assert volume_key(Path("C:/recordings")).startswith("C")


def test_runtime_guards_session_end_calls_finalize():
    calls = []
    guards = RuntimeGuards(lambda: calls.append("finalize"), name="test")
    guards.notify_session_end()
    assert calls == ["finalize"]
    assert guards.session_ending is True
