"""Windows WinEventHook + UIA/IAccessible interaction capture."""
from __future__ import annotations

import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Set

from src.interaction_events import (
    InteractionEvent,
    extract_document_from_title,
    extract_workspace_from_title,
    format_control_invoked,
    format_file_path,
    format_focus_changed,
    format_menu_opened,
    format_window_closed,
    format_window_minimized,
    format_window_opened,
    format_window_restored,
    looks_like_file_dialog_title,
)

logger = logging.getLogger(__name__)

EventCallback = Callable[[InteractionEvent], None]

# WinEvent constants
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MENUPOPUPSTART = 0x0006
EVENT_SYSTEM_MINIMIZESTART = 0x0016
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_CREATE = 0x8000
EVENT_OBJECT_DESTROY = 0x8001
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_HIDE = 0x8003
EVENT_OBJECT_FOCUS = 0x8005
EVENT_OBJECT_NAMECHANGE = 0x800C
EVENT_OBJECT_INVOKED = 0x8013

WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

OBJID_WINDOW = 0
OBJID_CLIENT = -4
OBJID_CARET = -8
OBJID_CURSOR = -9
OBJID_ALERT = -10
OBJID_SOUND = -11

CHILDID_SELF = 0


@dataclass
class CaptureConfig:
    """Runtime capture filters."""

    focus: bool = True
    window_lifecycle: bool = True
    control_invoke: bool = True
    menus: bool = True
    file_dialogs: bool = True
    title_path_heuristics: bool = True
    ignore_process_names: Set[str] = field(default_factory=set)
    include_own_process: bool = False

    def __post_init__(self) -> None:
        self.ignore_process_names = {
            str(n).strip().lower() for n in (self.ignore_process_names or set()) if str(n).strip()
        }


def _lsl_local_clock() -> Optional[float]:
    try:
        import pylsl

        return float(pylsl.local_clock())
    except Exception:
        return None


class InteractionCapture:
    """Background WinEventHook listener that emits InteractionEvent objects."""

    def __init__(self, config: CaptureConfig, on_event: EventCallback) -> None:
        if sys.platform != "win32":
            raise RuntimeError("InteractionCapture requires Windows (win32).")
        self.cfg = config
        self.on_event = on_event
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._hook = None
        self._win_event_proc = None
        self._user32 = None
        self._oleacc = None
        self._kernel32 = None
        self._own_pid = None
        self._last_focus_title: Optional[str] = None
        self._last_title_by_hwnd: Dict[int, str] = {}
        self._last_path_emitted: Optional[str] = None
        self._uia = None
        self._uia_ready = False

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_message_loop,
            name="InteractionCapture",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            # Wake GetMessage by posting WM_NULL to the thread if we can; otherwise join timeout.
            thread.join(timeout=timeout)
        self._thread = None

    def _run_message_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        oleacc = ctypes.WinDLL("oleacc", use_last_error=True)
        self._user32 = user32
        self._kernel32 = kernel32
        self._oleacc = oleacc
        self._own_pid = int(kernel32.GetCurrentProcessId())

        WinEventProcType = ctypes.WINFUNCTYPE(
            None,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )

        @WinEventProcType
        def _proc(h_win_event_hook, event, hwnd, id_object, id_child, thread_id, event_time):
            try:
                self._handle_win_event(int(event), int(hwnd or 0), int(id_object), int(id_child))
            except Exception as exc:
                logger.debug("WinEvent handler error: %s", exc)

        self._win_event_proc = _proc  # keep reference alive

        flags = WINEVENT_OUTOFCONTEXT
        if not self.cfg.include_own_process:
            flags |= WINEVENT_SKIPOWNPROCESS

        event_min = EVENT_SYSTEM_FOREGROUND
        event_max = EVENT_OBJECT_INVOKED
        hook = user32.SetWinEventHook(
            event_min,
            event_max,
            0,
            self._win_event_proc,
            0,
            0,
            flags,
        )
        if not hook:
            err = ctypes.get_last_error()
            logger.error("SetWinEventHook failed (error=%s)", err)
            return
        self._hook = hook
        self._init_uia()
        logger.info("Interaction WinEventHook installed")

        msg = wintypes.MSG()
        while not self._stop.is_set():
            # Peek + short sleep keeps CPU low while remaining responsive to stop.
            has_msg = user32.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 1)  # PM_REMOVE=1
            if has_msg:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            else:
                time.sleep(0.01)

        if self._hook:
            user32.UnhookWinEvent(self._hook)
            self._hook = None
        logger.info("Interaction WinEventHook removed")

    def _init_uia(self) -> None:
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            # CUIAutomation CLSID
            self._uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=None,
            )
            # Prefer typed interface when type library is available
            try:
                from comtypes.gen.UIAutomationClient import IUIAutomation  # type: ignore

                self._uia = self._uia.QueryInterface(IUIAutomation)
            except Exception:
                try:
                    uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
                    self._uia = self._uia.QueryInterface(uia_mod.IUIAutomation)
                except Exception:
                    pass
            self._uia_ready = self._uia is not None
            if self._uia_ready:
                logger.info("UI Automation client ready")
        except Exception as exc:
            self._uia = None
            self._uia_ready = False
            logger.warning("UI Automation unavailable (%s); using Win32/IAccessible only", exc)

    def _handle_win_event(self, event: int, hwnd: int, id_object: int, id_child: int) -> None:
        if hwnd == 0:
            return
        if id_object in (OBJID_CARET, OBJID_CURSOR, OBJID_SOUND):
            return

        process_name = self._process_name_for_hwnd(hwnd)
        if process_name and process_name.lower() in self.cfg.ignore_process_names:
            return
        if (
            not self.cfg.include_own_process
            and self._own_pid is not None
            and self._pid_for_hwnd(hwnd) == self._own_pid
        ):
            return

        title = self._window_title(hwnd)
        now = time.time()
        clock = _lsl_local_clock()

        if event == EVENT_SYSTEM_FOREGROUND and self.cfg.focus:
            if id_object != OBJID_WINDOW and id_object != OBJID_CLIENT:
                # Still accept; foreground is typically OBJID_WINDOW.
                pass
            if title and title == self._last_focus_title:
                return
            self._last_focus_title = title
            self._emit(
                InteractionEvent(
                    event_type="focus_changed",
                    summary=format_focus_changed(title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=title,
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            if self.cfg.title_path_heuristics:
                self._maybe_emit_title_path(title, process_name, hwnd, now, clock)
            if self.cfg.file_dialogs and looks_like_file_dialog_title(title):
                self._maybe_emit_file_dialog_path(hwnd, title, process_name, now, clock)
            return

        if event == EVENT_SYSTEM_MINIMIZESTART and self.cfg.window_lifecycle:
            if id_object != OBJID_WINDOW:
                return
            self._emit(
                InteractionEvent(
                    event_type="window_minimized",
                    summary=format_window_minimized(title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=title,
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            return

        if event == EVENT_SYSTEM_MINIMIZEEND and self.cfg.window_lifecycle:
            if id_object != OBJID_WINDOW:
                return
            self._emit(
                InteractionEvent(
                    event_type="window_restored",
                    summary=format_window_restored(title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=title,
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            return

        if event == EVENT_OBJECT_CREATE and self.cfg.window_lifecycle:
            if id_object != OBJID_WINDOW or id_child != CHILDID_SELF:
                return
            if not title or not self._is_top_level(hwnd):
                return
            self._last_title_by_hwnd[hwnd] = title
            self._emit(
                InteractionEvent(
                    event_type="window_opened",
                    summary=format_window_opened(title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=title,
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            return

        if event == EVENT_OBJECT_DESTROY and self.cfg.window_lifecycle:
            if id_object != OBJID_WINDOW or id_child != CHILDID_SELF:
                return
            old_title = self._last_title_by_hwnd.pop(hwnd, title)
            if not old_title:
                return
            self._emit(
                InteractionEvent(
                    event_type="window_closed",
                    summary=format_window_closed(old_title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=old_title,
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            return

        if event == EVENT_OBJECT_NAMECHANGE and self.cfg.title_path_heuristics:
            if id_object != OBJID_WINDOW or id_child != CHILDID_SELF:
                return
            if not self._is_top_level(hwnd):
                return
            prev = self._last_title_by_hwnd.get(hwnd)
            self._last_title_by_hwnd[hwnd] = title or prev or ""
            if title and title != prev:
                self._maybe_emit_title_path(title, process_name, hwnd, now, clock)
            return

        if event == EVENT_SYSTEM_MENUPOPUPSTART and self.cfg.menus:
            name, ctype = self._accessible_name(hwnd, id_object, id_child)
            self._emit(
                InteractionEvent(
                    event_type="menu_opened",
                    summary=format_menu_opened(name or title, title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=title,
                    control_name=name,
                    control_type=ctype or "Menu",
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            return

        if event == EVENT_OBJECT_INVOKED and self.cfg.control_invoke:
            name, ctype = self._accessible_name(hwnd, id_object, id_child)
            if not name and not ctype:
                name, ctype = self._uia_element_name(hwnd)
            root_title = title or self._root_window_title(hwnd)
            self._emit(
                InteractionEvent(
                    event_type="control_invoked",
                    summary=format_control_invoked(name, ctype, root_title),
                    wall_clock_unix=now,
                    lsl_local_clock=clock,
                    window_title=root_title,
                    control_name=name,
                    control_type=ctype,
                    process_name=process_name,
                    hwnd=hwnd,
                )
            )
            return

    def _emit(self, event: InteractionEvent) -> None:
        try:
            self.on_event(event)
        except Exception as exc:
            logger.debug("on_event failed: %s", exc)

    def _maybe_emit_title_path(
        self,
        title: Optional[str],
        process_name: Optional[str],
        hwnd: int,
        now: float,
        clock: Optional[float],
    ) -> None:
        path = extract_workspace_from_title(title) or extract_document_from_title(title)
        if not path or path == self._last_path_emitted:
            return
        self._last_path_emitted = path
        self._emit(
            InteractionEvent(
                event_type="file_path",
                summary=format_file_path(path, action="Open"),
                wall_clock_unix=now,
                lsl_local_clock=clock,
                window_title=title,
                path=path,
                process_name=process_name,
                hwnd=hwnd,
            )
        )

    def _maybe_emit_file_dialog_path(
        self,
        hwnd: int,
        title: Optional[str],
        process_name: Optional[str],
        now: float,
        clock: Optional[float],
    ) -> None:
        path = self._uia_file_dialog_filename(hwnd)
        if not path or path == self._last_path_emitted:
            return
        self._last_path_emitted = path
        action = "Save" if (title or "").lower().startswith("save") else "Open"
        self._emit(
            InteractionEvent(
                event_type="file_path",
                summary=format_file_path(path, action=action),
                wall_clock_unix=now,
                lsl_local_clock=clock,
                window_title=title,
                path=path,
                process_name=process_name,
                hwnd=hwnd,
                extra={"source": "file_dialog"},
            )
        )

    def _window_title(self, hwnd: int) -> Optional[str]:
        if not self._user32 or not hwnd:
            return None
        import ctypes

        length = self._user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return None
        buf = ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buf, length + 1)
        text = buf.value.strip()
        return text or None

    def _root_window_title(self, hwnd: int) -> Optional[str]:
        if not self._user32 or not hwnd:
            return None
        root = self._user32.GetAncestor(hwnd, 2)  # GA_ROOT=2
        return self._window_title(int(root or hwnd))

    def _is_top_level(self, hwnd: int) -> bool:
        if not self._user32 or not hwnd:
            return False
        style = self._user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
        WS_CHILD = 0x40000000
        return (style & WS_CHILD) == 0 and bool(self._user32.IsWindowVisible(hwnd))

    def _pid_for_hwnd(self, hwnd: int) -> Optional[int]:
        if not self._user32 or not hwnd:
            return None
        import ctypes
        from ctypes import wintypes

        pid = wintypes.DWORD()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) if pid.value else None

    def _process_name_for_hwnd(self, hwnd: int) -> Optional[str]:
        pid = self._pid_for_hwnd(hwnd)
        if not pid or not self._kernel32:
            return None
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = self._kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = wintypes.DWORD(260)
            QueryFullProcessImageNameW = getattr(self._kernel32, "QueryFullProcessImageNameW", None)
            if QueryFullProcessImageNameW is None:
                return None
            if not QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return None
            path = buf.value
            if not path:
                return None
            return path.rsplit("\\", 1)[-1]
        finally:
            self._kernel32.CloseHandle(handle)

    def _accessible_name(self, hwnd: int, id_object: int, id_child: int) -> tuple[Optional[str], Optional[str]]:
        """Resolve Name / Role via IAccessible (AccessibleObjectFromEvent)."""
        if not self._oleacc or not hwnd:
            return None, None
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", wintypes.BYTE * 8),
                ]

            # IID_IAccessible
            iid = GUID(
                0x618736E0,
                0x3C3D,
                0x11CF,
                (wintypes.BYTE * 8)(0x81, 0x0C, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71),
            )
            pacc = ctypes.c_void_p()
            var_child = ctypes.c_long()  # simplified; real VARIANT is larger — use comtypes if available
            # Prefer comtypes helper when present
            try:
                import comtypes
                import comtypes.client
                from comtypes import POINTER, COMMETHOD, GUID as CGUID, HRESULT, IUnknown
                from comtypes.automation import VARIANT

                class IAccessible(IUnknown):
                    _iid_ = CGUID("{618736e0-3c3d-11cf-810c-00aa00389b71}")

                ppacc = POINTER(IAccessible)()
                child = VARIANT()
                hr = self._oleacc.AccessibleObjectFromEvent(
                    hwnd,
                    id_object,
                    id_child,
                    ctypes.byref(ppacc),
                    ctypes.byref(child),
                )
                if hr != 0 or not ppacc:
                    return None, None
                # accName / accRole via late-bound if generated; fall back to UIA
                try:
                    name = ppacc.accName(child)
                except Exception:
                    name = None
                try:
                    role = ppacc.accRole(child)
                    role_s = str(role) if role is not None else None
                except Exception:
                    role_s = None
                return (str(name).strip() if name else None), role_s
            except Exception:
                return None, None
        except Exception as exc:
            logger.debug("AccessibleObjectFromEvent failed: %s", exc)
            return None, None

    def _uia_element_name(self, hwnd: int) -> tuple[Optional[str], Optional[str]]:
        if not self._uia_ready or not self._uia or not hwnd:
            return None, None
        try:
            element = self._uia.ElementFromHandle(hwnd)
            if element is None:
                return None, None
            name = getattr(element, "CurrentName", None)
            ctype = getattr(element, "CurrentLocalizedControlType", None) or getattr(
                element, "CurrentControlType", None
            )
            return (str(name).strip() if name else None), (str(ctype) if ctype else None)
        except Exception as exc:
            logger.debug("UIA ElementFromHandle failed: %s", exc)
            return None, None

    def _uia_file_dialog_filename(self, hwnd: int) -> Optional[str]:
        if not self._uia_ready or not self._uia or not hwnd:
            return None
        try:
            root = self._uia.ElementFromHandle(hwnd)
            if root is None:
                return None
            # UIA_EditControlTypeId = 50004; UIA_NamePropertyId = 30005
            # Look for common "File name:" edit or ComboBox edit.
            try:
                from comtypes.gen.UIAutomationClient import (  # type: ignore
                    TreeScope_Descendants,
                    UIA_EditControlTypeId,
                    UIA_NamePropertyId,
                )

                cond = self._uia.CreatePropertyCondition(UIA_NamePropertyId, "File name:")
                el = root.FindFirst(TreeScope_Descendants, cond)
                if el is None:
                    cond2 = self._uia.CreatePropertyCondition(UIA_EditControlTypeId, UIA_EditControlTypeId)
                    # Fallback: first edit control value
                    el = root.FindFirst(TreeScope_Descendants, self._uia.CreateTrueCondition())
                if el is None:
                    return None
                value = getattr(el, "CurrentName", None)
                # Prefer Value pattern if available
                try:
                    UIA_ValuePatternId = 10002
                    pattern = el.GetCurrentPattern(UIA_ValuePatternId)
                    if pattern is not None:
                        value = getattr(pattern, "CurrentValue", value)
                except Exception:
                    pass
                text = str(value or "").strip()
                return text or None
            except Exception:
                # Heuristic without generated typelib: walk is unavailable; give up.
                return None
        except Exception as exc:
            logger.debug("UIA file dialog scrape failed: %s", exc)
            return None
