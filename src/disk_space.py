"""Low free-space warnings for recording output volumes."""
from __future__ import annotations

import logging
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_BYTES_PER_GB = 1024 ** 3
DEFAULT_WARN_GB = 20.0
DEFAULT_CHECK_INTERVAL_S = 60.0
DEFAULT_REMIND_INTERVAL_S = 15 * 60.0

DiskUsageFn = Callable[[str], Tuple[int, int, int]]


@dataclass(frozen=True)
class DiskWarning:
    volume: str
    path: Path
    free_gb: float
    threshold_gb: float

    def message(self) -> str:
        return (
            f"Low disk space on {self.volume}: {self.free_gb:.1f} GB free "
            f"(warning threshold {self.threshold_gb:.0f} GB). Recording will continue."
        )


def volume_key(path: Path) -> str:
    resolved = Path(path).expanduser()
    try:
        resolved = resolved.resolve()
    except Exception:
        resolved = Path(path)
    drive = str(resolved.drive or "").strip()
    if drive:
        return drive.upper()
    anchor = str(resolved.anchor or "").strip()
    return anchor or str(resolved)


def low_disk_warn_gb_from_config(config: Optional[dict], default: float = DEFAULT_WARN_GB) -> float:
    if not config:
        return float(default)
    group = config.get("group") or {}
    if isinstance(group, dict) and group.get("low_disk_warn_gb") is not None:
        return float(group.get("low_disk_warn_gb"))
    for key in ("storage", "ddagrab", "interaction"):
        block = config.get(key) or {}
        if isinstance(block, dict) and block.get("low_disk_warn_gb") is not None:
            return float(block.get("low_disk_warn_gb"))
    return float(default)


class DiskSpaceMonitor:
    """Warn when recording volumes drop below a free-space threshold; never stops capture."""

    def __init__(
        self,
        *,
        threshold_gb: float = DEFAULT_WARN_GB,
        check_interval_s: float = DEFAULT_CHECK_INTERVAL_S,
        remind_interval_s: float = DEFAULT_REMIND_INTERVAL_S,
        disk_usage: DiskUsageFn = shutil.disk_usage,
    ) -> None:
        self.threshold_gb = float(threshold_gb)
        self.check_interval_s = float(check_interval_s)
        self.remind_interval_s = float(remind_interval_s)
        self._disk_usage = disk_usage
        self._last_check_at = 0.0
        self._warned_at: Dict[str, float] = {}
        self.active_warnings: List[DiskWarning] = []

    def due(self, now: Optional[float] = None) -> bool:
        stamp = time.monotonic() if now is None else float(now)
        return (stamp - self._last_check_at) >= self.check_interval_s or self._last_check_at <= 0

    def check(
        self,
        paths: Sequence[Path],
        *,
        now: Optional[float] = None,
        force: bool = False,
    ) -> List[DiskWarning]:
        stamp = time.monotonic() if now is None else float(now)
        if not force and not self.due(stamp):
            return []
        self._last_check_at = stamp

        by_volume: Dict[str, Path] = {}
        for raw in paths:
            path = Path(raw)
            key = volume_key(path)
            by_volume.setdefault(key, path)

        current: List[DiskWarning] = []
        to_emit: List[DiskWarning] = []
        seen = set()
        for volume, path in by_volume.items():
            seen.add(volume)
            probe = path if path.exists() else path.parent if path.parent.exists() else path
            try:
                usage = self._disk_usage(str(probe))
                free_bytes = int(usage[2] if len(usage) >= 3 else usage.free)  # type: ignore[union-attr]
            except Exception as exc:
                logger.debug("disk_usage failed for %s: %s", probe, exc)
                continue
            free_gb = free_bytes / float(_BYTES_PER_GB)
            if free_gb >= self.threshold_gb:
                self._warned_at.pop(volume, None)
                continue
            warning = DiskWarning(
                volume=volume,
                path=path,
                free_gb=free_gb,
                threshold_gb=self.threshold_gb,
            )
            current.append(warning)
            last = self._warned_at.get(volume)
            if last is None or (stamp - last) >= self.remind_interval_s:
                to_emit.append(warning)
                self._warned_at[volume] = stamp
        ## END for volume, path in by_volume.items()....

        for volume in list(self._warned_at):
            if volume not in seen:
                self._warned_at.pop(volume, None)
        ## END for volume in list(self._warned_at)....

        self.active_warnings = current
        return to_emit


def show_low_disk_warning(message: str, *, title: str = "Low disk space") -> None:
    logger.error("%s", message)
    if sys.platform != "win32":
        return

    def _popup() -> None:
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None,
                message,
                title,
                0x00000000 | 0x00000030 | 0x00040000 | 0x00010000,
            )
        except Exception:
            logger.exception("Failed to show low disk space warning")

    threading.Thread(target=_popup, name="low-disk-warning", daemon=True).start()


def collect_output_dirs(paths: Iterable[Path]) -> List[Path]:
    out: List[Path] = []
    seen = set()
    for path in paths:
        key = str(Path(path))
        if key in seen:
            continue
        seen.add(key)
        out.append(Path(path))
    ## END for path in paths....
    return out
