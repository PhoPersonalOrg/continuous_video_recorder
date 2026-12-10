---
name: Offline Presence Gap Analysis
overview: Add a standalone offline script that scans recorded webcam videos on disk, samples faces with OpenCV DNN, and reports long absence gaps (default >90 minutes), including across consecutive hourly segments. No changes to live recorders or recording-group.
todos:
  - id: face-sampler
    content: Add reusable face-only sampler (prefer DNN ResNet-10 SSD; cached Haar fallback) shared by the offline script
    status: completed
  - id: offline-analyzer
    content: Implement CLI script to sample videos, detect presence timeline, and emit absence gaps
    status: completed
  - id: multi-segment
    content: Chronologically stitch CAM_/Debut_ segments so gaps can span file boundaries via filename wall-clock times
    status: completed
  - id: report-output
    content: Write human-readable console summary plus optional JSON/CSV report
    status: completed
  - id: model-fetch
    content: Document or add a small helper to fetch OpenCV face DNN weights into models/
    status: completed
  - id: tests
    content: Unit tests for gap merging / timeline logic with synthetic presence series (no real video required)
    status: completed
isProject: false
---

# Offline presence-gap analysis (phase 1)

## Goal

**Do not modify** live capture, `recording-group`, FFmpeg graphs, or tray/UI. First ship a **standalone analyzer** for previously recorded webcam files so we can measure real “not in frame” stretches (especially gaps **>90 minutes**) before designing live auto-exit.

Live auto-exit / 6:30pm countdown remains **deferred** until this offline path validates detection quality on your archive.

## Detection method (offline)

Same reliability choice as before, but run after the fact:

- **OpenCV DNN ResNet-10 SSD face** on sparsely sampled frames (**~1 FPS** or 1 frame every N seconds).
- Haar only if DNN models are missing (cache the cascade).
- **Face-only** (no MOG2 motion): offline we care about “person facing camera,” and motion would invent false presence from lighting/curtains.
- Not face *recognition* — any face counts as in-frame.

Sampling keeps multi-hour `CAM_*.mkv` scans cheap (decode + detect a few frames per second of wall time, not every recorded frame).

## Inputs

Typical Debut webcam segments from configs like [`config_webcam_debut.yaml`](continuous_video_recorder/config_webcam_debut.yaml):

- Paths such as `H:/ScreenRecordings/REC_continuous_video_recorder`
- Names like `CAM_YYYY-MM-DDTHHMMSS.mkv` (hourly splits via `auto_split_duration`)
- Also accept `.mp4` / explicit file lists

CLI owns the path; do not hardcode drive letters.

## Behavior

```mermaid
flowchart LR
  files[Video files or folder] --> order[Sort by wall-clock start]
  order --> sample[Sample frames at 1 Hz]
  sample --> dnn[DNN face detect]
  dnn --> timeline[Presence timeline]
  timeline --> gaps[Absence gaps]
  gaps --> report[Console + JSON/CSV]
```

1. Discover videos (`*.mkv`, `*.mp4`) under a given root, or take explicit paths.
2. Parse start time from filename when possible (`CAM_…` / `Debut_…`); else use file mtime / container start = 0.
3. For each file, open with OpenCV `VideoCapture`, seek/sample at `--sample-interval` (default 1.0s), run face detect → list of `(abs_timestamp, present: bool)`.
4. **Stitch** consecutive segments into one timeline so a 2‑hour empty stretch split across two hourly files still reports as one gap.
5. Collapse consecutive absent samples into gaps; report those with duration `>= --min-absence-minutes` (default **90**).
6. Print a summary and optionally write `--report out.json` / `.csv` with per-gap start/end/duration and source file(s).

## Deliverables

| Piece | Location |
|---|---|
| Face helper (small extract/harden from [`detector.py`](continuous_video_recorder/src/detector.py), or thin wrapper) | e.g. `src/face_presence.py` |
| CLI analyzer | e.g. `examples/analyze_presence_gaps.py` + console script in [`pyproject.toml`](continuous_video_recorder/pyproject.toml) |
| DNN models | `models/` + short README note or `scripts/fetch_face_models.py` |
| Tests | Gap merge / stitch unit tests on synthetic timelines |

Example usage:

```bash
uv run analyze-presence-gaps "H:/ScreenRecordings/REC_continuous_video_recorder" --min-absence-minutes 90 --sample-interval 1 --report presence_gaps.json
```

## Explicitly out of scope (this phase)

- No changes to [`dshow_recorder.py`](continuous_video_recorder/src/dshow_recorder.py), [`recording_group.py`](continuous_video_recorder/src/recording_group.py), [`group_window.py`](continuous_video_recorder/src/group_window.py), or group YAML.
- No live countdown / auto-exit / 6:30pm policy.
- No desktop (ddagrab) analysis — webcam person-in-frame only.

## Later (not this plan)

After the offline report looks trustworthy on real recordings, revisit live group auto-exit (FFmpeg probe tee + countdown UI) as a separate phase.
