"""Offline presence timeline stitching and absence-gap reporting."""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2

from src.face_presence import FacePresenceDetector

logger = logging.getLogger(__name__)

_VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}
_CACHE_VERSION = 1
_CACHE_INDEX_NAME = "index.json"
_CACHE_ENTRIES_DIR = "entries"

# CAM_2026-06-22T185618.mkv  or  Debut_2026-06-22T18:56:18.mp4 (colon optional)
_FILENAME_TS_RE = re.compile(
    r"(?P<prefix>CAM_|Debut_)?"
    r"(?P<date>\d{4}-\d{2}-\d{2})"
    r"T"
    r"(?P<time>\d{2}:?\d{2}:?\d{2})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PresenceSample:
    """One presence observation on an absolute wall-clock timeline."""

    timestamp: datetime
    present: bool
    source_file: str
    offset_seconds: float


@dataclass(frozen=True)
class AbsenceGap:
    """A contiguous absence stretch meeting the minimum duration threshold."""

    start: datetime
    end: datetime
    duration_seconds: float
    source_files: Tuple[str, ...]

    @property
    def duration_minutes(self) -> float:
        return self.duration_seconds / 60.0


@dataclass
class AnalysisResult:
    samples: List[PresenceSample] = field(default_factory=list)
    gaps: List[AbsenceGap] = field(default_factory=list)
    files_analyzed: List[str] = field(default_factory=list)
    files_from_cache: List[str] = field(default_factory=list)
    files_newly_processed: List[str] = field(default_factory=list)
    cache_dir: Optional[str] = None
    detector_backend: str = "unknown"
    sample_interval_seconds: float = 1.0
    min_absence_seconds: float = 5400.0
    face_confidence: float = 0.5


def parse_wall_clock_from_filename(path: Path) -> Optional[datetime]:
    """Parse wall-clock start from CAM_/Debut_ style filenames."""
    match = _FILENAME_TS_RE.search(path.stem)
    if match is None:
        return None
    date_s = match.group("date")
    time_raw = match.group("time").replace(":", "")
    if len(time_raw) != 6:
        return None
    try:
        return datetime.strptime(f"{date_s}T{time_raw}", "%Y-%m-%dT%H%M%S")
    except ValueError:
        return None


def resolve_segment_start(path: Path) -> datetime:
    """Best-effort wall-clock start: filename timestamp, else file mtime."""
    parsed = parse_wall_clock_from_filename(path)
    if parsed is not None:
        return parsed
    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return datetime.fromtimestamp(0)


def discover_video_files(paths: Sequence[Path], *, recursive: bool = False) -> List[Path]:
    """Expand folders/files into a sorted unique list of video paths."""
    found: List[Path] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            pattern_iter = path.rglob("*") if recursive else path.glob("*")
            candidates = [p for p in pattern_iter if p.is_file() and p.suffix.lower() in _VIDEO_SUFFIXES]
        elif path.is_file():
            candidates = [path] if path.suffix.lower() in _VIDEO_SUFFIXES else []
            if not candidates:
                logger.warning("Skipping non-video file: %s", path)
        else:
            logger.warning("Path not found: %s", path)
            continue
        for candidate in candidates:
            key = str(candidate.resolve())
            if key in seen:
                continue
            seen.add(key)
            found.append(candidate.resolve())
    found.sort(key=lambda p: (resolve_segment_start(p), p.name.lower()))
    return found


def collapse_absence_gaps(
    samples: Sequence[PresenceSample],
    *,
    min_absence_seconds: float,
    sample_interval_seconds: float = 1.0,
) -> List[AbsenceGap]:
    """Collapse consecutive absent samples into gaps >= ``min_absence_seconds``.

    Gap end is the last absent sample timestamp plus one sample interval
    (half-open style duration covering the final sample's window).
    """
    if not samples:
        return []

    ordered = sorted(samples, key=lambda s: s.timestamp)
    gaps: List[AbsenceGap] = []
    run_start: Optional[PresenceSample] = None
    run_last: Optional[PresenceSample] = None
    run_files: List[str] = []

    def _flush() -> None:
        nonlocal run_start, run_last, run_files
        if run_start is None or run_last is None:
            return
        end = run_last.timestamp + timedelta(seconds=max(0.0, sample_interval_seconds))
        duration = (end - run_start.timestamp).total_seconds()
        if duration + 1e-9 >= min_absence_seconds:
            # Preserve first-seen order of source files
            unique_files: List[str] = []
            for name in run_files:
                if name not in unique_files:
                    unique_files.append(name)
            gaps.append(
                AbsenceGap(
                    start=run_start.timestamp,
                    end=end,
                    duration_seconds=duration,
                    source_files=tuple(unique_files),
                )
            )
        run_start = None
        run_last = None
        run_files = []

    for sample in ordered:
        if not sample.present:
            if run_start is None:
                run_start = sample
                run_files = [sample.source_file]
            elif sample.source_file not in run_files:
                run_files.append(sample.source_file)
            run_last = sample
        else:
            _flush()
    _flush()
    return gaps


def sample_video_presence(
    path: Path,
    detector: FacePresenceDetector,
    *,
    sample_interval_seconds: float = 1.0,
    segment_start: Optional[datetime] = None,
) -> List[PresenceSample]:
    """Sample faces from a single video file at a fixed wall-clock interval."""
    if sample_interval_seconds <= 0:
        raise ValueError("sample_interval_seconds must be > 0")

    start = segment_start if segment_start is not None else resolve_segment_start(path)
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        logger.error("Could not open video: %s", path)
        return []

    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if fps <= 1e-6:
            fps = 30.0
            logger.warning("%s: missing FPS; assuming %.1f", path.name, fps)

        duration_s = frame_count / fps if frame_count > 0 else 0.0
        if duration_s <= 0:
            # Fallback: read sequentially until EOF while tracking time via FPS
            duration_s = None  # type: ignore[assignment]

        samples: List[PresenceSample] = []
        source_name = path.name
        next_t = 0.0
        use_seek = frame_count > 0

        if use_seek and duration_s is not None:
            while next_t < duration_s:
                frame_idx = int(round(next_t * fps))
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                present = detector.detect_face(frame)
                samples.append(
                    PresenceSample(
                        timestamp=start + timedelta(seconds=next_t),
                        present=present,
                        source_file=source_name,
                        offset_seconds=next_t,
                    )
                )
                next_t += sample_interval_seconds
        else:
            frame_i = 0
            step = max(1, int(round(fps * sample_interval_seconds)))
            while True:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                if frame_i % step == 0:
                    offset = frame_i / fps
                    present = detector.detect_face(frame)
                    samples.append(
                        PresenceSample(
                            timestamp=start + timedelta(seconds=offset),
                            present=present,
                            source_file=source_name,
                            offset_seconds=offset,
                        )
                    )
                frame_i += 1
        return samples
    finally:
        cap.release()


def default_cache_dir_for_paths(paths: Sequence[Path]) -> Path:
    """Pick a cache root: first existing directory input, else CWD."""
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            return path.resolve() / ".presence_gap_cache"
        if path.is_file():
            return path.resolve().parent / ".presence_gap_cache"
    return Path.cwd() / ".presence_gap_cache"


def _file_fingerprint(path: Path) -> Dict[str, Any]:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "size": int(stat.st_size),
        "mtime_ns": int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
    }


def _cache_entry_id(resolved_path: str) -> str:
    return hashlib.sha256(resolved_path.encode("utf-8")).hexdigest()[:40]


def _params_match(
    entry: Dict[str, Any],
    *,
    sample_interval_seconds: float,
    face_confidence: float,
    detector_backend: str,
) -> bool:
    return (
        float(entry.get("sample_interval_seconds", -1)) == float(sample_interval_seconds)
        and float(entry.get("face_confidence", -1)) == float(face_confidence)
        and str(entry.get("detector_backend", "")) == str(detector_backend)
        and int(entry.get("cache_version", 0)) == _CACHE_VERSION
    )


class PresenceSampleCache:
    """Persistent per-video sample cache keyed by path + size + mtime + analyze params."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.entries_dir = self.cache_dir / _CACHE_ENTRIES_DIR
        self.index_path = self.cache_dir / _CACHE_INDEX_NAME
        self._index: Dict[str, Any] = {"version": _CACHE_VERSION, "entries": {}}
        self._load_index()

    def _load_index(self) -> None:
        if not self.index_path.exists():
            return
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("entries"), dict):
                self._index = payload
                self._index.setdefault("version", _CACHE_VERSION)
                self._index.setdefault("entries", {})
        except Exception as exc:
            logger.warning("Could not read cache index %s: %s", self.index_path, exc)

    def save_index(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.entries_dir.mkdir(parents=True, exist_ok=True)
        self.index_path.write_text(json.dumps(self._index, indent=2), encoding="utf-8")

    def _entry_path(self, resolved_path: str) -> Path:
        return self.entries_dir / f"{_cache_entry_id(resolved_path)}.json"

    def try_load(
        self,
        path: Path,
        *,
        sample_interval_seconds: float,
        face_confidence: float,
        detector_backend: str,
    ) -> Optional[List[PresenceSample]]:
        try:
            fp = _file_fingerprint(path)
        except OSError:
            return None
        resolved = fp["path"]
        meta = self._index.get("entries", {}).get(resolved)
        if not isinstance(meta, dict):
            return None
        if int(meta.get("size", -1)) != fp["size"] or int(meta.get("mtime_ns", -1)) != fp["mtime_ns"]:
            return None
        if not _params_match(
            meta,
            sample_interval_seconds=sample_interval_seconds,
            face_confidence=face_confidence,
            detector_backend=detector_backend,
        ):
            return None

        entry_file = self._entry_path(resolved)
        if not entry_file.exists():
            return None
        try:
            payload = json.loads(entry_file.read_text(encoding="utf-8"))
            segment_start = datetime.fromisoformat(payload["segment_start"])
            samples: List[PresenceSample] = []
            for row in payload.get("samples", []):
                offset = float(row["offset_seconds"])
                samples.append(
                    PresenceSample(
                        timestamp=segment_start + timedelta(seconds=offset),
                        present=bool(row["present"]),
                        source_file=path.name,
                        offset_seconds=offset,
                    )
                )
            return samples
        except Exception as exc:
            logger.warning("Corrupt cache entry for %s: %s", path.name, exc)
            return None

    def store(
        self,
        path: Path,
        samples: Sequence[PresenceSample],
        *,
        sample_interval_seconds: float,
        face_confidence: float,
        detector_backend: str,
        segment_start: datetime,
    ) -> None:
        try:
            fp = _file_fingerprint(path)
        except OSError as exc:
            logger.warning("Cannot fingerprint %s for cache: %s", path, exc)
            return

        resolved = fp["path"]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.entries_dir.mkdir(parents=True, exist_ok=True)

        entry_payload = {
            "cache_version": _CACHE_VERSION,
            "path": resolved,
            "source_file": path.name,
            "segment_start": segment_start.isoformat(sep=" "),
            "sample_interval_seconds": float(sample_interval_seconds),
            "face_confidence": float(face_confidence),
            "detector_backend": detector_backend,
            "samples": [
                {"offset_seconds": s.offset_seconds, "present": s.present}
                for s in samples
            ],
        }
        entry_file = self._entry_path(resolved)
        entry_file.write_text(json.dumps(entry_payload), encoding="utf-8")

        self._index.setdefault("entries", {})[resolved] = {
            "cache_version": _CACHE_VERSION,
            "size": fp["size"],
            "mtime_ns": fp["mtime_ns"],
            "sample_interval_seconds": float(sample_interval_seconds),
            "face_confidence": float(face_confidence),
            "detector_backend": detector_backend,
            "segment_start": segment_start.isoformat(sep=" "),
            "sample_count": len(samples),
            "entry_file": entry_file.name,
            "source_file": path.name,
        }
        # Persist immediately so interrupted runs keep completed files.
        self.save_index()


def analyze_paths(
    paths: Sequence[Path],
    *,
    min_absence_minutes: float = 90.0,
    sample_interval_seconds: float = 1.0,
    face_confidence: float = 0.5,
    models_dir: Optional[Path] = None,
    recursive: bool = False,
    detector: Optional[FacePresenceDetector] = None,
    cache_dir: Optional[Path] = None,
    use_cache: bool = True,
    refresh_cache: bool = False,
) -> AnalysisResult:
    """Discover videos, sample presence (with optional cache), stitch timelines, find gaps."""
    files = discover_video_files(paths, recursive=recursive)
    det = detector or FacePresenceDetector(face_confidence=face_confidence, models_dir=models_dir)

    cache: Optional[PresenceSampleCache] = None
    resolved_cache_dir: Optional[Path] = None
    if use_cache:
        resolved_cache_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir_for_paths(paths)
        cache = PresenceSampleCache(resolved_cache_dir)
        logger.info("Presence sample cache: %s", resolved_cache_dir)

    all_samples: List[PresenceSample] = []
    from_cache: List[str] = []
    newly_processed: List[str] = []

    for path in files:
        segment_start = resolve_segment_start(path)
        samples: Optional[List[PresenceSample]] = None
        if cache is not None and not refresh_cache:
            samples = cache.try_load(
                path,
                sample_interval_seconds=sample_interval_seconds,
                face_confidence=face_confidence,
                detector_backend=det.backend,
            )
            if samples is not None:
                logger.info(
                    "Cache hit %s (%d samples, start=%s)",
                    path.name,
                    len(samples),
                    segment_start.isoformat(sep=" "),
                )
                from_cache.append(path.name)

        if samples is None:
            logger.info("Sampling %s (start=%s)", path.name, segment_start.isoformat(sep=" "))
            samples = sample_video_presence(
                path,
                det,
                sample_interval_seconds=sample_interval_seconds,
                segment_start=segment_start,
            )
            logger.info("  %d samples (%d present)", len(samples), sum(1 for s in samples if s.present))
            newly_processed.append(path.name)
            if cache is not None:
                cache.store(
                    path,
                    samples,
                    sample_interval_seconds=sample_interval_seconds,
                    face_confidence=face_confidence,
                    detector_backend=det.backend,
                    segment_start=segment_start,
                )

        all_samples.extend(samples)

    if cache is not None:
        logger.info(
            "Cache summary: %d new file(s), %d cache hit(s) → %s",
            len(newly_processed),
            len(from_cache),
            resolved_cache_dir,
        )

    all_samples.sort(key=lambda s: s.timestamp)
    min_absence_seconds = float(min_absence_minutes) * 60.0
    gaps = collapse_absence_gaps(
        all_samples,
        min_absence_seconds=min_absence_seconds,
        sample_interval_seconds=sample_interval_seconds,
    )
    return AnalysisResult(
        samples=all_samples,
        gaps=gaps,
        files_analyzed=[p.name for p in files],
        files_from_cache=from_cache,
        files_newly_processed=newly_processed,
        cache_dir=str(resolved_cache_dir) if resolved_cache_dir is not None else None,
        detector_backend=det.backend,
        sample_interval_seconds=sample_interval_seconds,
        min_absence_seconds=min_absence_seconds,
        face_confidence=face_confidence,
    )


def _fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_console_report(result: AnalysisResult) -> str:
    """Human-readable summary of absence gaps."""
    lines: List[str] = []
    lines.append("Presence gap analysis")
    lines.append("=" * 60)
    lines.append(f"Files analyzed     : {len(result.files_analyzed)}")
    lines.append(f"From cache         : {len(result.files_from_cache)}")
    lines.append(f"Newly processed    : {len(result.files_newly_processed)}")
    if result.cache_dir:
        lines.append(f"Cache directory    : {result.cache_dir}")
    lines.append(f"Detector backend   : {result.detector_backend}")
    lines.append(f"Sample interval    : {result.sample_interval_seconds:g}s")
    lines.append(f"Min absence        : {_fmt_duration(result.min_absence_seconds)}")
    lines.append(f"Total samples      : {len(result.samples)}")
    if result.samples:
        present_n = sum(1 for s in result.samples if s.present)
        lines.append(
            f"Present samples    : {present_n} ({100.0 * present_n / len(result.samples):.1f}%)"
        )
        lines.append(
            f"Timeline span      : {_fmt_dt(result.samples[0].timestamp)} → {_fmt_dt(result.samples[-1].timestamp)}"
        )
    lines.append(f"Gaps found         : {len(result.gaps)}")
    lines.append("")
    if not result.gaps:
        lines.append("No absence gaps met the minimum duration threshold.")
        return "\n".join(lines)

    for i, gap in enumerate(result.gaps, start=1):
        files = ", ".join(gap.source_files)
        lines.append(f"Gap {i}:")
        lines.append(f"  Start    : {_fmt_dt(gap.start)}")
        lines.append(f"  End      : {_fmt_dt(gap.end)}")
        lines.append(f"  Duration : {_fmt_duration(gap.duration_seconds)} ({gap.duration_minutes:.1f} min)")
        lines.append(f"  Files    : {files}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_report(result: AnalysisResult, report_path: Path) -> None:
    """Write JSON or CSV report based on file suffix."""
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = report_path.suffix.lower()
    if suffix == ".csv":
        _write_csv_report(result, report_path)
    else:
        _write_json_report(result, report_path)


def _write_json_report(result: AnalysisResult, report_path: Path) -> None:
    payload = {
        "detector_backend": result.detector_backend,
        "sample_interval_seconds": result.sample_interval_seconds,
        "face_confidence": result.face_confidence,
        "min_absence_seconds": result.min_absence_seconds,
        "cache_dir": result.cache_dir,
        "files_analyzed": result.files_analyzed,
        "files_from_cache": result.files_from_cache,
        "files_newly_processed": result.files_newly_processed,
        "sample_count": len(result.samples),
        "present_sample_count": sum(1 for s in result.samples if s.present),
        "gaps": [
            {
                "start": gap.start.isoformat(sep=" "),
                "end": gap.end.isoformat(sep=" "),
                "duration_seconds": gap.duration_seconds,
                "duration_minutes": gap.duration_minutes,
                "source_files": list(gap.source_files),
            }
            for gap in result.gaps
        ],
    }
    report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_csv_report(result: AnalysisResult, report_path: Path) -> None:
    with report_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["start", "end", "duration_seconds", "duration_minutes", "source_files"],
        )
        writer.writeheader()
        for gap in result.gaps:
            writer.writerow(
                {
                    "start": gap.start.isoformat(sep=" "),
                    "end": gap.end.isoformat(sep=" "),
                    "duration_seconds": f"{gap.duration_seconds:.3f}",
                    "duration_minutes": f"{gap.duration_minutes:.3f}",
                    "source_files": "|".join(gap.source_files),
                }
            )
