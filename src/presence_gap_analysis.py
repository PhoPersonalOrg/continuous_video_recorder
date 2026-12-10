"""Offline presence timeline stitching and absence-gap reporting."""
from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import cv2

from src.face_presence import FacePresenceDetector

logger = logging.getLogger(__name__)

_VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}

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
    detector_backend: str = "unknown"
    sample_interval_seconds: float = 1.0
    min_absence_seconds: float = 5400.0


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


def analyze_paths(
    paths: Sequence[Path],
    *,
    min_absence_minutes: float = 90.0,
    sample_interval_seconds: float = 1.0,
    face_confidence: float = 0.5,
    models_dir: Optional[Path] = None,
    recursive: bool = False,
    detector: Optional[FacePresenceDetector] = None,
) -> AnalysisResult:
    """Discover videos, sample presence, stitch timelines, and find gaps."""
    files = discover_video_files(paths, recursive=recursive)
    det = detector or FacePresenceDetector(face_confidence=face_confidence, models_dir=models_dir)
    all_samples: List[PresenceSample] = []

    for path in files:
        logger.info("Sampling %s (start=%s)", path.name, resolve_segment_start(path).isoformat(sep=" "))
        samples = sample_video_presence(
            path,
            det,
            sample_interval_seconds=sample_interval_seconds,
            segment_start=resolve_segment_start(path),
        )
        logger.info("  %d samples (%d present)", len(samples), sum(1 for s in samples if s.present))
        all_samples.extend(samples)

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
        detector_backend=det.backend,
        sample_interval_seconds=sample_interval_seconds,
        min_absence_seconds=min_absence_seconds,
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
        "min_absence_seconds": result.min_absence_seconds,
        "files_analyzed": result.files_analyzed,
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
