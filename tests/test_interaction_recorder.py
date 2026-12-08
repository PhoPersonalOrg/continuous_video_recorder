"""Unit tests for interaction event formatting, LSL helpers, config, and recorder I/O."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from src.config_loader import ConfigLoader
from src.interaction_events import (
    InteractionEvent,
    extract_document_from_title,
    extract_workspace_from_title,
    format_control_invoked,
    format_file_path,
    format_focus_changed,
    looks_like_file_dialog_title,
)
from src.lsl_source_id import compute_modality_lsl_source_id
from src.lsl_trigger import LSLTrigger
from src.recording_group import InteractionManagedSource, build_managed_source

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_format_focus_and_close_summaries():
    assert format_focus_changed("VSCode") == 'Focus Changed to window "VSCode"'
    assert (
        format_control_invoked("Close", "title bar", "Cursor - continuous_video_recorder")
        == 'Clicked Titlebar \'X\' Button for Window "Cursor - continuous_video_recorder".'
    )


def test_path_heuristics_and_file_dialog_titles():
    assert extract_workspace_from_title(
        r"C:\work\SomeProjectName.code-workspace - Cursor"
    ) == r"C:\work\SomeProjectName.code-workspace"
    assert (
        extract_document_from_title("main.py - continuous_video_recorder - Cursor")
        == "main.py"
    )
    assert format_file_path("SomeProjectName.code-workspace") == 'Open Project > "SomeProjectName.code-workspace"'
    assert format_file_path(r"C:\tmp\notes.md") == 'Open File > "notes.md"'
    assert looks_like_file_dialog_title("Open File")
    assert looks_like_file_dialog_title("Save As")
    assert not looks_like_file_dialog_title("Notepad")


def test_interaction_event_text_and_metadata():
    event = InteractionEvent(
        event_type="focus_changed",
        summary='Focus Changed to window "VSCode"',
        wall_clock_unix=1_700_000_000.123,
        lsl_local_clock=42.5,
        window_title="VSCode",
        process_name="Code.exe",
    )
    line = event.text_line()
    assert 'Focus Changed to window "VSCode"' in line
    meta = event.to_metadata()
    assert meta["event_type"] == "focus_changed"
    assert meta["window_title"] == "VSCode"
    assert meta["lsl_local_clock"] == 42.5


def test_config_interaction_yaml_loads_and_validates():
    cfg = ConfigLoader.load_config(REPO_ROOT / "config_interaction.yaml")
    assert cfg["capture"]["backend"] == "interaction"
    assert cfg["interaction"]["write_text_log"] is True
    assert cfg["lsl"]["stream_name"] == "InteractionEvents"
    assert ConfigLoader._derive_default_source_label(cfg, "fallback") == "Interaction Events"


def test_compute_modality_lsl_source_id_auto_and_explicit():
    auto_cfg = {
        "lsl": {"auto_source_id": True, "source_id": "ignored"},
    }
    sid = compute_modality_lsl_source_id(auto_cfg, modality="interaction", role="desktop")
    assert sid.endswith("_interaction_desktop")

    fixed_cfg = {
        "lsl": {"auto_source_id": False, "source_id": "my_interaction_outlet"},
    }
    assert compute_modality_lsl_source_id(fixed_cfg, modality="interaction") == "my_interaction_outlet"


def test_lsl_trigger_send_event_with_metadata():
    samples: List[List[str]] = []

    class _FakeOutlet:
        def push_sample(self, marker):
            samples.append(list(marker))

    cfg = {
        "lsl": {
            "enabled": True,
            "auto_source_id": False,
            "source_id": "test_interaction",
            "stream_name": "InteractionEvents",
            "stream_type": "Events",
            "include_metadata": True,
        }
    }
    with patch("src.lsl_trigger.lsl_available", True), patch.object(
        LSLTrigger, "_create_stream", lambda self: None
    ):
        trig = LSLTrigger(cfg, modality="interaction")
        trig.enabled = True
        trig.outlet = _FakeOutlet()
        trig.send_event("Focus Changed to window \"VSCode\"", {"event_type": "focus_changed"})
        trig.send_start_marker({"filename": "x.txt"})

    assert len(samples) == 2
    assert samples[0][0] == 'Focus Changed to window "VSCode"'
    assert json.loads(samples[0][1])["event_type"] == "focus_changed"
    assert samples[1][0] == "RECORDING_START"


@pytest.mark.skipif(sys.platform != "win32", reason="InteractionRecorder is Windows-only")
def test_interaction_recorder_writes_logs_with_mocked_capture(tmp_path: Path):
    from src.interaction_recorder import InteractionRecorder

    cfg: Dict[str, Any] = {
        "capture": {"backend": "interaction"},
        "interaction": {
            "output_dir": str(tmp_path / "logs"),
            "write_text_log": True,
            "write_jsonl": True,
            "filename_pattern": "interaction_test",
            "auto_split_duration": 0,
            "events": {"focus": True},
            "ignore_process_names": [],
            "include_own_process": False,
        },
        "lsl": {"enabled": False},
    }

    captured_cb = {}

    class _FakeCapture:
        def __init__(self, config, on_event):
            captured_cb["on_event"] = on_event
            self.is_running = False

        def start(self):
            self.is_running = True

        def stop(self, timeout: float = 5.0):
            self.is_running = False

    with patch("src.interaction_recorder.InteractionCapture", _FakeCapture), patch(
        "src.interaction_recorder.LSLTrigger"
    ) as lsl_cls:
        lsl_inst = MagicMock()
        lsl_cls.return_value = lsl_inst
        rec = InteractionRecorder(cfg)
        rec.start()
        assert rec.is_running
        event = InteractionEvent(
            event_type="focus_changed",
            summary='Focus Changed to window "VSCode"',
            wall_clock_unix=1_700_000_000.0,
            window_title="VSCode",
        )
        captured_cb["on_event"](event)
        text_path = rec.get_current_file()
        assert text_path is not None and text_path.exists()
        split_path = rec.split_recording()
        assert split_path is not None
        rec.stop()

    text = text_path.read_text(encoding="utf-8")
    assert 'Focus Changed to window "VSCode"' in text
    jsonl_path = text_path.with_suffix(".jsonl")
    assert jsonl_path.exists()
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("event_type") == "focus_changed" for r in rows)
    lsl_inst.send_event.assert_called()


def test_build_managed_source_interaction():
    cfg = ConfigLoader.load_config(REPO_ROOT / "config_interaction.yaml")
    src = build_managed_source(
        {
            "id": "interaction_events",
            "label": "Interaction Events",
            "resolved_config": cfg,
            "config_path": str(REPO_ROOT / "config_interaction.yaml"),
            "restart_on_error": True,
        }
    )
    assert isinstance(src, InteractionManagedSource)
    assert src.backend == "interaction"
    assert src.get_output_dir() == Path(cfg["interaction"]["output_dir"])
