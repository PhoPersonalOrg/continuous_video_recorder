"""Interaction / state-change recorder: capture + LSL + optional text/JSONL output."""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, TextIO

from src.interaction_capture import CaptureConfig, InteractionCapture
from src.interaction_events import InteractionEvent
from src.lsl_trigger import LSLTrigger

logger = logging.getLogger(__name__)


class InteractionRecorder:
    """Records meaningful Windows UI state changes to LSL and optional log files."""

    def __init__(self, config: Dict[str, Any]) -> None:
        if sys.platform != "win32":
            raise RuntimeError("InteractionRecorder requires Windows (win32).")
        self.config = config
        inter = dict(config.get("interaction", {}) or {})
        self.output_dir = Path(inter.get("output_dir", "./interaction_logs"))
        self.write_text_log = bool(inter.get("write_text_log", True))
        self.write_jsonl = bool(inter.get("write_jsonl", True))
        self.filename_pattern = str(
            inter.get("filename_pattern", "interaction_%Y-%m-%d_%H-%M-%S")
        ).strip()
        self.auto_split_duration = float(inter.get("auto_split_duration", 3600) or 0)
        events_cfg = inter.get("events", {}) or {}
        ignore = inter.get("ignore_process_names", []) or []
        self._capture_cfg = CaptureConfig(
            focus=bool(events_cfg.get("focus", True)),
            window_lifecycle=bool(events_cfg.get("window_lifecycle", True)),
            control_invoke=bool(events_cfg.get("control_invoke", True)),
            menus=bool(events_cfg.get("menus", True)),
            file_dialogs=bool(events_cfg.get("file_dialogs", True)),
            title_path_heuristics=bool(events_cfg.get("title_path_heuristics", True)),
            ignore_process_names=set(str(x) for x in ignore),
            include_own_process=bool(inter.get("include_own_process", False)),
        )

        self._lock = threading.RLock()
        self._running = False
        self._capture: Optional[InteractionCapture] = None
        self._lsl: Optional[LSLTrigger] = None
        self._text_fp: Optional[TextIO] = None
        self._jsonl_fp: Optional[TextIO] = None
        self._current_text_path: Optional[Path] = None
        self._current_jsonl_path: Optional[Path] = None
        self._segment_started_at: Optional[float] = None
        self._session_started_at: Optional[float] = None
        self._event_count = 0
        self._segment_index = 0
        self._error_message: Optional[str] = None
        self._supervisor: Optional[threading.Thread] = None
        self._stop_supervisor = threading.Event()
        self._event_listener: Optional[Callable[[InteractionEvent], None]] = None

    def set_event_listener(
        self, listener: Optional[Callable[[InteractionEvent], None]]
    ) -> None:
        with self._lock:
            self._event_listener = listener

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def error_message(self) -> Optional[str]:
        with self._lock:
            return self._error_message

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self._error_message = None
            self._lsl = LSLTrigger(self.config, modality="interaction", modality_role="desktop")
            self._open_segment_files()
            self._capture = InteractionCapture(self._capture_cfg, on_event=self._on_event)
            try:
                self._capture.start()
            except Exception as exc:
                self._error_message = str(exc)
                self._close_segment_files()
                if self._lsl is not None:
                    self._lsl.close()
                    self._lsl = None
                raise
            self._running = True
            self._session_started_at = time.time()
            self._segment_started_at = self._session_started_at
            self._stop_supervisor.clear()
            self._supervisor = threading.Thread(
                target=self._supervise_loop,
                name="InteractionRecorderSupervisor",
                daemon=True,
            )
            self._supervisor.start()

        self._emit_session("session_start", "SESSION_START")
        logger.info(
            "InteractionRecorder started (out=%s text=%s jsonl=%s)",
            self.output_dir,
            self.write_text_log,
            self.write_jsonl,
        )

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            capture = self._capture
            self._capture = None
            self._stop_supervisor.set()
            supervisor = self._supervisor
            self._supervisor = None

        if capture is not None:
            capture.stop()
        if supervisor is not None and supervisor.is_alive():
            supervisor.join(timeout=2.0)

        self._emit_session("session_stop", "SESSION_STOP")

        with self._lock:
            self._close_segment_files()
            if self._lsl is not None:
                self._lsl.close()
                self._lsl = None
        logger.info("InteractionRecorder stopped (events=%d)", self._event_count)

    def split_recording(self) -> Optional[Path]:
        """Rotate log files; returns new text path (or jsonl if text disabled)."""
        with self._lock:
            if not self._running:
                return None
            self._close_segment_files()
            self._segment_index += 1
            self._open_segment_files()
            self._segment_started_at = time.time()
            path = self._current_text_path or self._current_jsonl_path
        logger.info("InteractionRecorder split -> %s", path)
        return path

    def get_current_file(self) -> Optional[Path]:
        with self._lock:
            return self._current_text_path or self._current_jsonl_path

    def get_output_dir(self) -> Path:
        return self.output_dir

    def status(self) -> Dict[str, Any]:
        with self._lock:
            duration = 0.0
            if self._segment_started_at is not None and self._running:
                duration = max(0.0, time.time() - self._segment_started_at)
            return {
                "is_running": self._running,
                "event_count": self._event_count,
                "segment_index": self._segment_index,
                "current_text_path": str(self._current_text_path) if self._current_text_path else None,
                "current_jsonl_path": str(self._current_jsonl_path) if self._current_jsonl_path else None,
                "output_dir": str(self.output_dir),
                "duration_seconds": duration,
                "error_message": self._error_message,
            }

    def _supervise_loop(self) -> None:
        while not self._stop_supervisor.wait(timeout=1.0):
            if self.auto_split_duration <= 0:
                continue
            with self._lock:
                started = self._segment_started_at
                running = self._running
            if not running or started is None:
                continue
            if (time.time() - started) >= self.auto_split_duration:
                try:
                    self.split_recording()
                except Exception as exc:
                    logger.warning("Auto-split failed: %s", exc)

    def _segment_stem(self) -> str:
        stamp = datetime.now().strftime(self.filename_pattern)
        if self._segment_index > 0:
            return f"{stamp}_seg{self._segment_index:03d}"
        return stamp

    def _open_segment_files(self) -> None:
        stem = self._segment_stem()
        if self.write_text_log:
            path = self.output_dir / f"{stem}.txt"
            self._text_fp = path.open("a", encoding="utf-8", newline="\n")
            self._current_text_path = path
        else:
            self._text_fp = None
            self._current_text_path = None
        if self.write_jsonl:
            path = self.output_dir / f"{stem}.jsonl"
            self._jsonl_fp = path.open("a", encoding="utf-8", newline="\n")
            self._current_jsonl_path = path
        else:
            self._jsonl_fp = None
            self._current_jsonl_path = None

    def _close_segment_files(self) -> None:
        for fp in (self._text_fp, self._jsonl_fp):
            if fp is not None:
                try:
                    fp.flush()
                    fp.close()
                except Exception:
                    pass
        self._text_fp = None
        self._jsonl_fp = None

    def _emit_session(self, event_type: str, summary: str) -> None:
        event = InteractionEvent(
            event_type=event_type,
            summary=summary,
            wall_clock_unix=time.time(),
            lsl_local_clock=_safe_lsl_clock(),
            extra={
                "segment_index": self._segment_index,
                "filename": (self.get_current_file().name if self.get_current_file() else None),
            },
        )
        self._write_event(event, count=False)

    def _on_event(self, event: InteractionEvent) -> None:
        self._write_event(event, count=True)
        with self._lock:
            listener = self._event_listener
        if listener is None:
            return
        try:
            listener(event)
        except Exception:
            logger.exception("Interaction event listener failed")

    def _write_event(self, event: InteractionEvent, *, count: bool) -> None:
        with self._lock:
            if count:
                self._event_count += 1
            if self._text_fp is not None:
                self._text_fp.write(event.text_line() + "\n")
                self._text_fp.flush()
            if self._jsonl_fp is not None:
                self._jsonl_fp.write(json.dumps(event.to_metadata(), ensure_ascii=False) + "\n")
                self._jsonl_fp.flush()
            lsl = self._lsl
        if lsl is not None:
            lsl.send_event(event.summary, event.to_metadata())


def _safe_lsl_clock() -> Optional[float]:
    try:
        import pylsl

        return float(pylsl.local_clock())
    except Exception:
        return None
