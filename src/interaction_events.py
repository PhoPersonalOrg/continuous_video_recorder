"""Interaction event model, summaries, and file/path heuristics (platform-agnostic)."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


_WORKSPACE_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:[\\/])?[^\s\"']+?\.(?:code-workspace|code-workspace\.json))\b",
    re.IGNORECASE,
)
_TITLE_FILE_RE = re.compile(
    r"^(?P<name>.+?\.(?:py|md|txt|json|yaml|yml|toml|ts|tsx|js|jsx|cs|cpp|h|rs|go|java|ipynb))"
    r"(?:\s+[•·\-—|]\s+|\s+-\s+)(?P<app>.+)$",
    re.IGNORECASE,
)
_VSCODE_LIKE_SUFFIXES = (
    " - Visual Studio Code",
    " - Code - OSS",
    " - Cursor",
    " - VSCodium",
)


@dataclass
class InteractionEvent:
    """One meaningful UI / state-change event."""

    event_type: str
    summary: str
    wall_clock_unix: float
    lsl_local_clock: Optional[float] = None
    window_title: Optional[str] = None
    control_name: Optional[str] = None
    control_type: Optional[str] = None
    path: Optional[str] = None
    process_name: Optional[str] = None
    hwnd: Optional[int] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_metadata(self) -> Dict[str, Any]:
        """JSON-serializable metadata for LSL channel 1 / JSONL."""
        payload = asdict(self)
        extra = payload.pop("extra", {}) or {}
        for key, value in extra.items():
            if key not in payload or payload[key] in (None, "", {}, []):
                payload[key] = value
        return {k: v for k, v in payload.items() if v is not None and v != "" and v != {}}

    def text_line(self) -> str:
        """Human-readable log line with ISO-8601 timestamp."""
        ts = datetime.fromtimestamp(self.wall_clock_unix, tz=timezone.utc).astimezone()
        stamp = ts.isoformat(timespec="milliseconds")
        return f"{stamp} {self.summary}"


def quote_name(value: Optional[str]) -> str:
    """Quote a window/control name for summaries."""
    text = (value or "").strip() or "(unknown)"
    return f'"{text}"'


def format_focus_changed(window_title: Optional[str]) -> str:
    return f"Focus Changed to window {quote_name(window_title)}"


def format_window_opened(window_title: Optional[str]) -> str:
    return f"Window Opened {quote_name(window_title)}"


def format_window_closed(window_title: Optional[str]) -> str:
    return f"Window Closed {quote_name(window_title)}"


def format_window_minimized(window_title: Optional[str]) -> str:
    return f"Window Minimized {quote_name(window_title)}"


def format_window_restored(window_title: Optional[str]) -> str:
    return f"Window Restored {quote_name(window_title)}"


def format_control_invoked(
    control_name: Optional[str],
    control_type: Optional[str],
    window_title: Optional[str],
) -> str:
    name = (control_name or "").strip() or "(unnamed)"
    ctype = (control_type or "Control").strip() or "Control"
    # Match example phrasing for common title-bar close affordances.
    lowered = name.lower()
    if lowered in {"close", "x", "close window"} and "title" in ctype.lower():
        return f"Clicked Titlebar 'X' Button for Window {quote_name(window_title)}."
    if lowered in {"close", "x"} or ctype.lower() in {"title bar", "titlebar"}:
        if "close" in lowered or lowered == "x":
            return f"Clicked Titlebar 'X' Button for Window {quote_name(window_title)}."
    return f"Invoked {ctype} {quote_name(name)} in Window {quote_name(window_title)}"


def format_menu_opened(menu_name: Optional[str], window_title: Optional[str]) -> str:
    return f"Menu Opened {quote_name(menu_name)} in Window {quote_name(window_title)}"


def format_file_path(path: str, *, action: str = "Open") -> str:
    """Build a path-oriented summary; workspace files use Open Project phrasing."""
    name = Path(path).name
    if name.lower().endswith(".code-workspace") or name.lower().endswith(".code-workspace.json"):
        return f'Open Project > "{name}"'
    return f'{action} File > "{name}"'


def extract_workspace_from_title(title: Optional[str]) -> Optional[str]:
    """Return a .code-workspace path/name embedded in a window title, if any."""
    if not title:
        return None
    match = _WORKSPACE_RE.search(title)
    if match:
        return match.group("path").strip()
    return None


def extract_document_from_title(title: Optional[str]) -> Optional[str]:
    """Best-effort document name from VS Code / Cursor / editor-style titles."""
    if not title:
        return None
    workspace = extract_workspace_from_title(title)
    if workspace:
        return workspace
    for suffix in _VSCODE_LIKE_SUFFIXES:
        if title.endswith(suffix):
            head = title[: -len(suffix)].strip()
            if head:
                # Often "file — folder" or "file - folder"
                for sep in (" — ", " - ", " • ", " · ", " | "):
                    if sep in head:
                        left = head.split(sep, 1)[0].strip()
                        if left:
                            return left
                return head
    match = _TITLE_FILE_RE.match(title.strip())
    if match:
        return match.group("name").strip()
    return None


def looks_like_file_dialog_title(title: Optional[str]) -> bool:
    if not title:
        return False
    lowered = title.strip().lower()
    prefixes = (
        "open",
        "save",
        "save as",
        "open file",
        "open folder",
        "open workspace",
        "select folder",
        "browse for folder",
    )
    return any(lowered == p or lowered.startswith(p + " ") or lowered.startswith(p + " -") for p in prefixes)
