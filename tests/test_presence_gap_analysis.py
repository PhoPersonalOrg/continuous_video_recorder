"""Unit tests for offline presence gap timeline logic (no real video required)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import List

from src.presence_gap_analysis import (
    AbsenceGap,
    AnalysisResult,
    PresenceSample,
    PresenceSampleCache,
    collapse_absence_gaps,
    discover_video_files,
    format_console_report,
    parse_wall_clock_from_filename,
    resolve_segment_start,
    write_report,
)


def _sample(ts: datetime, present: bool, source: str = "CAM_a.mkv", offset: float = 0.0) -> PresenceSample:
    return PresenceSample(timestamp=ts, present=present, source_file=source, offset_seconds=offset)


def test_parse_wall_clock_from_cam_filename():
    path = Path("CAM_2026-06-22T185618.mkv")
    assert parse_wall_clock_from_filename(path) == datetime(2026, 6, 22, 18, 56, 18)


def test_parse_wall_clock_from_debut_filename_with_colons():
    path = Path("Debut_2026-06-22T18:56:18.mp4")
    assert parse_wall_clock_from_filename(path) == datetime(2026, 6, 22, 18, 56, 18)


def test_parse_wall_clock_returns_none_for_unrelated_name():
    assert parse_wall_clock_from_filename(Path("random_clip.mkv")) is None


def test_resolve_segment_start_prefers_filename(tmp_path: Path):
    path = tmp_path / "CAM_2026-01-15T120000.mkv"
    path.write_bytes(b"")
    assert resolve_segment_start(path) == datetime(2026, 1, 15, 12, 0, 0)


def test_discover_video_files_sorts_by_wall_clock(tmp_path: Path):
    later = tmp_path / "CAM_2026-01-15T130000.mkv"
    earlier = tmp_path / "CAM_2026-01-15T120000.mkv"
    other = tmp_path / "notes.txt"
    later.write_bytes(b"")
    earlier.write_bytes(b"")
    other.write_text("x", encoding="utf-8")

    found = discover_video_files([tmp_path])
    assert [p.name for p in found] == ["CAM_2026-01-15T120000.mkv", "CAM_2026-01-15T130000.mkv"]


def test_collapse_short_absence_ignored():
    t0 = datetime(2026, 1, 1, 10, 0, 0)
    samples = [
        _sample(t0 + timedelta(seconds=i), present=False)
        for i in range(0, 60, 1)  # 60s absent
    ]
    gaps = collapse_absence_gaps(samples, min_absence_seconds=90 * 60, sample_interval_seconds=1.0)
    assert gaps == []


def test_collapse_long_absence_reported():
    t0 = datetime(2026, 1, 1, 10, 0, 0)
    # 91 minutes of absence at 60s sampling
    samples = [
        _sample(t0 + timedelta(seconds=i * 60), present=False)
        for i in range(0, 92)
    ]
    gaps = collapse_absence_gaps(samples, min_absence_seconds=90 * 60, sample_interval_seconds=60.0)
    assert len(gaps) == 1
    assert gaps[0].duration_seconds >= 90 * 60
    assert gaps[0].start == t0


def test_collapse_stitches_across_source_files():
    """Absence continuing from one hourly file into the next merges into one gap."""
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    samples = []
    # File A: last 50 minutes absent
    for i in range(50):
        samples.append(
            _sample(
                t0 + timedelta(minutes=i),
                present=False,
                source="CAM_2026-01-01T120000.mkv",
                offset=float(i * 60),
            )
        )
    # File B: first 50 minutes absent (starts at 13:00)
    t1 = datetime(2026, 1, 1, 13, 0, 0)
    for i in range(50):
        samples.append(
            _sample(
                t1 + timedelta(minutes=i),
                present=False,
                source="CAM_2026-01-01T130000.mkv",
                offset=float(i * 60),
            )
        )
    gaps = collapse_absence_gaps(samples, min_absence_seconds=90 * 60, sample_interval_seconds=60.0)
    assert len(gaps) == 1
    assert gaps[0].source_files == (
        "CAM_2026-01-01T120000.mkv",
        "CAM_2026-01-01T130000.mkv",
    )
    assert gaps[0].duration_minutes >= 90.0


def test_collapse_splits_on_presence():
    t0 = datetime(2026, 1, 1, 8, 0, 0)
    samples = []
    # Gap 1: 100 min absent
    for i in range(100):
        samples.append(_sample(t0 + timedelta(minutes=i), present=False, source="a.mkv"))
    # Present briefly
    samples.append(_sample(t0 + timedelta(minutes=100), present=True, source="a.mkv"))
    # Gap 2: another 100 min absent
    for i in range(101, 201):
        samples.append(_sample(t0 + timedelta(minutes=i), present=False, source="b.mkv"))

    gaps = collapse_absence_gaps(samples, min_absence_seconds=90 * 60, sample_interval_seconds=60.0)
    assert len(gaps) == 2
    assert gaps[0].source_files == ("a.mkv",)
    assert gaps[1].source_files == ("b.mkv",)


def test_format_console_report_includes_gap_count():
    gap = AbsenceGap(
        start=datetime(2026, 1, 1, 10, 0, 0),
        end=datetime(2026, 1, 1, 12, 0, 0),
        duration_seconds=7200.0,
        source_files=("CAM_a.mkv",),
    )
    result = AnalysisResult(
        samples=[_sample(datetime(2026, 1, 1, 9, 0, 0), True)],
        gaps=[gap],
        files_analyzed=["CAM_a.mkv"],
        detector_backend="haar",
        sample_interval_seconds=1.0,
        min_absence_seconds=5400.0,
    )
    text = format_console_report(result)
    assert "Gaps found         : 1" in text
    assert "2h 00m 00s" in text


def test_write_json_and_csv_report(tmp_path: Path):
    gap = AbsenceGap(
        start=datetime(2026, 1, 1, 10, 0, 0),
        end=datetime(2026, 1, 1, 12, 0, 0),
        duration_seconds=7200.0,
        source_files=("CAM_a.mkv", "CAM_b.mkv"),
    )
    result = AnalysisResult(
        gaps=[gap],
        files_analyzed=["CAM_a.mkv", "CAM_b.mkv"],
        files_from_cache=["CAM_a.mkv"],
        files_newly_processed=["CAM_b.mkv"],
        cache_dir=str(tmp_path / ".presence_gap_cache"),
        detector_backend="dnn",
    )

    json_path = tmp_path / "gaps.json"
    write_report(result, json_path)
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["gaps"][0]["duration_minutes"] == 120.0
    assert payload["gaps"][0]["source_files"] == ["CAM_a.mkv", "CAM_b.mkv"]
    assert payload["files_from_cache"] == ["CAM_a.mkv"]
    assert payload["files_newly_processed"] == ["CAM_b.mkv"]

    csv_path = tmp_path / "gaps.csv"
    write_report(result, csv_path)
    csv_text = csv_path.read_text(encoding="utf-8")
    assert "duration_minutes" in csv_text
    assert "CAM_a.mkv|CAM_b.mkv" in csv_text


def test_presence_sample_cache_roundtrip(tmp_path: Path):
    video = tmp_path / "CAM_2026-01-01T120000.mkv"
    video.write_bytes(b"fake-video-bytes")
    segment_start = datetime(2026, 1, 1, 12, 0, 0)
    samples: List[PresenceSample] = [
        PresenceSample(segment_start, True, video.name, 0.0),
        PresenceSample(segment_start + timedelta(seconds=1), False, video.name, 1.0),
    ]

    cache = PresenceSampleCache(tmp_path / ".presence_gap_cache")
    cache.store(
        video,
        samples,
        sample_interval_seconds=1.0,
        face_confidence=0.5,
        detector_backend="haar",
        segment_start=segment_start,
    )
    cache.save_index()

    loaded = cache.try_load(
        video,
        sample_interval_seconds=1.0,
        face_confidence=0.5,
        detector_backend="haar",
    )
    assert loaded is not None
    assert len(loaded) == 2
    assert loaded[0].present is True
    assert loaded[1].present is False
    assert loaded[1].offset_seconds == 1.0


def test_presence_sample_cache_miss_on_param_change(tmp_path: Path):
    video = tmp_path / "CAM_2026-01-01T120000.mkv"
    video.write_bytes(b"fake-video-bytes")
    segment_start = datetime(2026, 1, 1, 12, 0, 0)
    samples = [PresenceSample(segment_start, True, video.name, 0.0)]

    cache = PresenceSampleCache(tmp_path / ".presence_gap_cache")
    cache.store(
        video,
        samples,
        sample_interval_seconds=1.0,
        face_confidence=0.5,
        detector_backend="haar",
        segment_start=segment_start,
    )
    cache.save_index()

    assert (
        cache.try_load(
            video,
            sample_interval_seconds=2.0,
            face_confidence=0.5,
            detector_backend="haar",
        )
        is None
    )


def test_presence_sample_cache_miss_on_mtime_change(tmp_path: Path):
    video = tmp_path / "CAM_2026-01-01T120000.mkv"
    video.write_bytes(b"fake-video-bytes")
    segment_start = datetime(2026, 1, 1, 12, 0, 0)
    samples = [PresenceSample(segment_start, True, video.name, 0.0)]

    cache = PresenceSampleCache(tmp_path / ".presence_gap_cache")
    cache.store(
        video,
        samples,
        sample_interval_seconds=1.0,
        face_confidence=0.5,
        detector_backend="haar",
        segment_start=segment_start,
    )
    cache.save_index()

    video.write_bytes(b"fake-video-bytes-changed")
    assert (
        cache.try_load(
            video,
            sample_interval_seconds=1.0,
            face_confidence=0.5,
            detector_backend="haar",
        )
        is None
    )


def test_format_console_report_includes_cache_stats():
    result = AnalysisResult(
        files_analyzed=["a.mkv", "b.mkv"],
        files_from_cache=["a.mkv"],
        files_newly_processed=["b.mkv"],
        cache_dir="/tmp/.presence_gap_cache",
        detector_backend="dnn",
    )
    text = format_console_report(result)
    assert "From cache         : 1" in text
    assert "Newly processed    : 1" in text
    assert "Cache directory    : /tmp/.presence_gap_cache" in text
