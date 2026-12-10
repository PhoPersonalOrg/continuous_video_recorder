"""Offline presence-gap analysis for recorded webcam videos.

Samples faces sparsely (default 1 Hz) with OpenCV DNN (Haar fallback), stitches
hourly CAM_/Debut_ segments by wall-clock filename timestamps, and reports
absence stretches longer than a threshold (default 90 minutes).

Usage:
    uv run analyze-presence-gaps "H:/ScreenRecordings/REC_continuous_video_recorder"
    uv run analyze-presence-gaps ./recordings --min-absence-minutes 90 --sample-interval 1 --report presence_gaps.json
    uv run analyze-presence-gaps file1.mkv file2.mkv --recursive
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from src.face_presence import default_models_dir
from src.presence_gap_analysis import analyze_paths, format_console_report, write_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Analyze recorded videos for long periods without a face in frame.",
    )
    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="Video file(s) and/or folder(s) containing CAM_/Debut_ recordings",
    )
    parser.add_argument(
        "--min-absence-minutes",
        type=float,
        default=90.0,
        help="Minimum absence duration to report (default: 90)",
    )
    parser.add_argument(
        "--sample-interval",
        type=float,
        default=1.0,
        dest="sample_interval_seconds",
        help="Seconds between sampled frames (default: 1.0)",
    )
    parser.add_argument(
        "--face-confidence",
        type=float,
        default=0.5,
        help="DNN face confidence threshold (default: 0.5)",
    )
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=None,
        help=f"Directory with deploy.prototxt + caffemodel (default: {default_models_dir()})",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Recurse into subfolders when a path is a directory",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write gaps to .json or .csv path",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if args.sample_interval_seconds <= 0:
        logging.error("--sample-interval must be > 0")
        return 2
    if args.min_absence_minutes <= 0:
        logging.error("--min-absence-minutes must be > 0")
        return 2

    result = analyze_paths(
        args.paths,
        min_absence_minutes=args.min_absence_minutes,
        sample_interval_seconds=args.sample_interval_seconds,
        face_confidence=args.face_confidence,
        models_dir=args.models_dir,
        recursive=args.recursive,
    )

    if not result.files_analyzed:
        logging.error("No video files found in the given paths.")
        return 1

    report_text = format_console_report(result)
    print(report_text)

    if args.report is not None:
        write_report(result, args.report)
        logging.info("Wrote report: %s", args.report)

    return 0


if __name__ == "__main__":
    sys.exit(main())
