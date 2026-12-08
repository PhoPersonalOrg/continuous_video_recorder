---
name: Interaction Event Recorder
overview: Add a Windows-only interaction/state-change recorder modality that emits rich UI Automation events (plus detectable file/path signals) as an LSL string stream and optional timestamped text/JSONL files, available both standalone and as a Recording Group backend.
todos:
  - id: config
    content: Add interaction defaults, validation, and config_interaction.yaml
    status: completed
  - id: lsl-extend
    content: Add LSLTrigger.send_event + non-camera source_id helper
    status: completed
  - id: capture-engine
    content: Implement WinEventHook + UIA enrichment + file/path heuristics
    status: completed
  - id: recorder
    content: Build InteractionRecorder with LSL + optional txt/jsonl + split
    status: completed
  - id: standalone
    content: Add interaction_example.py and pyproject script/deps
    status: completed
  - id: group-adapter
    content: Wire InteractionManagedSource, build_managed_source, singleton key
    status: completed
  - id: tests-docs
    content: Add unit tests and README modality section
    status: completed
isProject: false
---

# Interaction Event Recorder Modality

## Goal

Add a fourth capture backend (`capture.backend: interaction`) that watches meaningful Windows UI state changes, pushes timestamped LSL samples, and optionally writes human-readable logs like:

```text
2026-05-04T15:12:01.234 Clicked Titlebar 'X' Button for Window "Cursor - continuous_video_recorder".
2026-05-04T15:12:02.010 Focus Changed to window "VSCode"
2026-05-04T15:12:05.880 Open Project > "SomeProjectName.code-workspace"
```

Defaults locked from your choices: **rich UIA + file/path signals**, **standalone + Recording Group**, **no keystroke/password capture**.

## Architecture

```mermaid
flowchart LR
  WinHooks["WinEventHook + UIA"] --> Queue[Event queue]
  Queue --> Recorder[InteractionRecorder]
  Recorder --> LSL["LSL cf_string outlet"]
  Recorder --> Files["optional .txt / .jsonl"]
  Recorder --> Adapter[InteractionManagedSource]
  Adapter --> Group[RecordingGroupManager]
  Standalone[interaction_example.py] --> Recorder
```

Mirror the DDAGrab modality shape:
- Core engine: new [`src/interaction_recorder.py`](src/interaction_recorder.py)
- Standalone entry: new [`examples/interaction_example.py`](examples/interaction_example.py) + `pyproject` script `interaction-events`
- Group adapter: `InteractionManagedSource` in [`src/recording_group.py`](src/recording_group.py) via `build_managed_source`
- Config: new [`config_interaction.yaml`](config_interaction.yaml) + defaults/validation in [`src/config_loader.py`](src/config_loader.py)

## Capture stack (Windows)

Use a hybrid that can produce the example phrasing without raw input hooks:

1. **`SetWinEventHook` (ctypes)** for window/system events:
   - foreground/focus changes
   - window create/destroy/minimize/restore/move-size end
   - title changes when useful
2. **UI Automation (COM via `comtypes` + UIAutomationClient)** to enrich hwnds into named controls:
   - Automation events for Invoke / Selection / MenuOpened / StructureChanged where available
   - Resolve clicked/invoked element Name, ControlType, LocalizedControlType, enclosing Window Name
3. **File/path signals** (best-effort, no app plugins):
   - File Open/Save dialogs: read File name edit / selected item via UIA
   - Title/path heuristics for common apps (e.g. `*.code-workspace`, ` - Visual Studio Code`, Cursor title suffixes)
   - Emit lines like `Open Project > "SomeProjectName.code-workspace"` when a workspace/file path is detectable

Explicit non-goals for v1:
- No low-level keyboard/mouse hooks (`WH_KEYBOARD_LL` / `WH_MOUSE_LL`) — avoids keylogging and password fields
- No app-specific IDE extension APIs
- Non-Windows platforms: backend refuses to start with a clear error

Dependency: add Windows-only `comtypes` (UIA type library). Prefer COM UIA over the higher-level `uiautomation` package for fewer surprise globals and clearer threading control.

## Event model and outputs

Internal event dataclass (approx):
- `event_type` (`focus_changed`, `control_invoked`, `window_opened`, `window_closed`, `menu_opened`, `file_path`, `session_start`, `session_stop`, …)
- `summary` — human line without timestamp
- `window_title`, `control_name`, `control_type`, `path` (optional)
- `wall_clock_unix`, `lsl_local_clock`

**LSL** — generalize [`src/lsl_trigger.py`](src/lsl_trigger.py) with `send_event(marker_value, metadata=None)` (start/stop become thin wrappers). Interaction outlet defaults:
- `stream_name: InteractionEvents`, `stream_type: Events`, irregular `cf_string`
- channel 0 = `summary` (or session markers)
- channel 1 = JSON metadata when `include_metadata: true`
- `source_id`: hostname-based via extended [`src/lsl_source_id.py`](src/lsl_source_id.py) helper for non-camera modalities (e.g. `{hostname}_interaction_desktop`), not webcam serials

**Files** (optional, config-gated):
- `interaction_YYYYMMDD_HHMMSS.txt` — `ISO8601 summary` lines
- matching `.jsonl` — one structured object per event
- `split()` rotates both files (group tray Split / auto-split if configured)
- flush after each event (crash-safe enough for logs)

## Config surface

New block in defaults + `config_interaction.yaml`:

```yaml
capture:
  backend: interaction

interaction:
  output_dir: ./interaction_logs
  write_text_log: true
  write_jsonl: true
  filename_pattern: "interaction_%Y-%m-%d_%H-%M-%S"
  auto_split_duration: 3600   # 0 = no auto-split
  events:
    focus: true
    window_lifecycle: true
    control_invoke: true
    menus: true
    file_dialogs: true
    title_path_heuristics: true
  ignore_process_names: []    # optional noise filter
  include_own_process: false

lsl:
  enabled: true
  stream_name: InteractionEvents
  stream_type: Events
  auto_source_id: true
  include_metadata: true
```

Extend `_validate_config` backend allowlist to include `interaction`, plus light validation of the new block.

## Group / singleton / packaging

- [`build_managed_source`](src/recording_group.py): `backend == "interaction"` → `InteractionManagedSource` implementing the existing `ManagedRecordingSource` contract (`start`/`stop`/`split`/`get_current_file`/`status_snapshot`; `supports_preview` = false).
- [`derive_source_lock_keys`](src/source_singleton.py): single machine-wide key `interaction:desktop` so only one interaction logger runs.
- Optional third source entry in a sample group YAML (or short README note) pointing at `config_interaction.yaml`.
- [`pyproject.toml`](pyproject.toml): script `interaction-events = "examples.interaction_example:main"` + Windows dep `comtypes`; regenerate launcher scripts via uv-launcher after.
- Unit tests: event formatting / path heuristics / config validation with mocked hooks (no live UIA required in CI). One optional smoke test marked for manual Windows runs.

## Implementation order

1. Config defaults + validation + `config_interaction.yaml`
2. `send_event` on `LSLTrigger` + non-camera `source_id` helper
3. WinEventHook + UIA enrichment engine + file/path heuristics
4. `InteractionRecorder` (session lifecycle, file writers, LSL pushes, split)
5. Standalone example + pyproject script
6. `InteractionManagedSource` + factory/lock wiring
7. Tests + brief README section for the new modality
