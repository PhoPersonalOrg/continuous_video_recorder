"""Windows interaction / state-change event recorder runner.

Usage:
    python examples/interaction_example.py
    python examples/interaction_example.py --out D:\\logs\\interaction
    uv run interaction-events --config config_interaction.yaml

Note:
    Must run inside the interactive Windows user session (not a Session 0 service).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import threading
from typing import List, Optional

from src.config_loader import ConfigLoader
from src.interaction_recorder import InteractionRecorder
from src.source_singleton import SourceAlreadyLockedError, acquire_config_locks
from src.disk_space import DiskSpaceMonitor, low_disk_warn_gb_from_config, show_low_disk_warning
from src.runtime_guards import RuntimeGuards
from src.utils import setup_logging, setup_signal_handlers

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config_interaction.yaml"


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for the interaction event recorder."""
    parser = argparse.ArgumentParser(
        description="Windows UI interaction / state-change event recorder (LSL + optional logs)."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=_DEFAULT_CONFIG_PATH,
        help=f"Path to YAML config file (default: {_DEFAULT_CONFIG_PATH.name}).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for .txt / .jsonl logs.",
    )
    parser.add_argument(
        "--no-text",
        action="store_true",
        help="Disable human-readable .txt log output.",
    )
    parser.add_argument(
        "--no-jsonl",
        action="store_true",
        help="Disable structured .jsonl log output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point for `interaction-events` and `python examples/interaction_example.py`."""
    if sys.platform != "win32":
        print("ERROR: interaction-events requires Windows.", file=sys.stderr)
        return 1

    args = build_arg_parser().parse_args(argv)
    config = ConfigLoader.load_config(args.config)
    config.setdefault("capture", {})["backend"] = "interaction"
    inter_cfg = config.setdefault("interaction", {})

    if args.out is not None:
        inter_cfg["output_dir"] = str(args.out)
    if args.no_text:
        inter_cfg["write_text_log"] = False
    if args.no_jsonl:
        inter_cfg["write_jsonl"] = False

    out_dir = Path(inter_cfg.get("output_dir", "./interaction_logs"))
    log = setup_logging(log_dir=out_dir / "logs")

    try:
        source_lock = acquire_config_locks(
            config,
            program="interaction-events",
            config_path=args.config,
        )
    except SourceAlreadyLockedError as exc:
        log.error("%s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    recorder = InteractionRecorder(config)
    shutdown_event = threading.Event()

    def _on_shutdown() -> None:
        shutdown_event.set()
        recorder.stop()
        source_lock.release()

    setup_signal_handlers(_on_shutdown)
    guards = RuntimeGuards(_on_shutdown, name="interaction-events")
    disk_monitor = DiskSpaceMonitor(threshold_gb=low_disk_warn_gb_from_config(config))

    try:
        recorder.start()
        guards.install()
        log.info("Interaction recorder running; writing to %s", out_dir)
        for warning in disk_monitor.check([Path(out_dir)], force=True):
            show_low_disk_warning(warning.message())
        ## END for warning in disk_monitor.check(...)....
        while not shutdown_event.wait(timeout=60.0):
            snap = recorder.status()
            log.info(
                "Heartbeat: events=%d segment=%d file=%s",
                snap["event_count"],
                snap["segment_index"],
                snap.get("current_text_path") or snap.get("current_jsonl_path"),
            )
            for warning in disk_monitor.check([Path(out_dir)]):
                show_low_disk_warning(warning.message())
            ## END for warning in disk_monitor.check([Path(out_dir)])....
    except Exception as exc:
        log.error("Failed to run interaction recorder: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        source_lock.release()
        return 1
    finally:
        guards.uninstall()
        recorder.stop()
        source_lock.release()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
