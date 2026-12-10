"""Download OpenCV ResNet-10 SSD face detector weights into models/.

Fetches:
  - deploy.prototxt
  - res10_300x300_ssd_iter_140000.caffemodel

from the official opencv/opencv GitHub repository (raw).

Usage:
    uv run python scripts/fetch_face_models.py
    uv run python scripts/fetch_face_models.py --models-dir ./models
"""
from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_MODELS = _REPO_ROOT / "models"

_BASE = "https://raw.githubusercontent.com/opencv/opencv/master/samples/dnn/face_detector"
_FILES = {
    "deploy.prototxt": f"{_BASE}/deploy.prototxt",
    # Large caffemodel is stored via Git LFS in some mirrors; use opencv_3rdparty release asset style URL
    "res10_300x300_ssd_iter_140000.caffemodel": (
        "https://raw.githubusercontent.com/opencv/opencv_3rdparty/"
        "dnn_samples_face_detector_20170830/res10_300x300_ssd_iter_140000.caffemodel"
    ),
}


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {dest.name} ...")
    with urllib.request.urlopen(url, timeout=120) as resp:
        data = resp.read()
    if len(data) < 1024:
        raise RuntimeError(f"Download too small for {dest.name} ({len(data)} bytes) from {url}")
    dest.write_bytes(data)
    print(f"  Wrote {dest} ({len(data):,} bytes)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch OpenCV DNN face detector models")
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=_DEFAULT_MODELS,
        help=f"Destination directory (default: {_DEFAULT_MODELS})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if files already exist",
    )
    args = parser.parse_args(argv)

    models_dir: Path = args.models_dir
    models_dir.mkdir(parents=True, exist_ok=True)

    for name, url in _FILES.items():
        dest = models_dir / name
        if dest.exists() and not args.force:
            print(f"Already present: {dest} ({dest.stat().st_size:,} bytes)")
            continue
        try:
            download(url, dest)
        except Exception as exc:
            print(f"ERROR fetching {name}: {exc}", file=sys.stderr)
            return 1

    print("Done. FacePresenceDetector will prefer DNN when these files are present.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
