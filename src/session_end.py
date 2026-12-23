"""Detect Windows shutdown/logoff so recording-group can finalize files immediately."""
from __future__ import annotations

import logging
import sys
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6
WS_OVERLAPPED = 0x00000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000


class SessionEndWatcher:
    """Watch Win32 session-end, console shutdown/logoff, and Qt commit-data requests."""

    def __init__(self, on_session_end: Callable[[], None]) -> None:
        self._on_session_end = on_session_end
        self._ending = threading.Event()
        self._started = False
        self._hwnd: Optional[int] = None
        self._wndproc_ref: Any = None
        self._ctrl_handler_ref: Any = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._user32 = None
        self._kernel32 = None
        self._qt_bound = False
        self._class_name: Optional[str] = None
        self._hinstance: Any = None
        self._shutdown_block_reason: Optional[str] = None

    @property
    def session_ending(self) -> bool:
        return self._ending.is_set()

    def notify_session_end(self) -> None:
        """Mark session-end and invoke the shutdown callback once per notification."""
        first = not self._ending.is_set()
        self._ending.set()
        if first:
            logger.info("Windows session end detected; exiting without prompts")
        try:
            self._on_session_end()
        except Exception:
            logger.exception("Session-end shutdown callback failed")

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if sys.platform != "win32":
            return
        try:
            self._install_console_handler()
        except Exception:
            logger.exception("Failed to install console session-end handler")
        try:
            self._start_message_window()
        except Exception:
            logger.exception("Failed to start session-end message window")
        self.bind_qt()

    def block_shutdown(self, reason: str) -> None:
        self._shutdown_block_reason = reason
        hwnd = self._hwnd
        user32 = self._user32
        if sys.platform != "win32" or not hwnd or user32 is None:
            return
        try:
            user32.ShutdownBlockReasonCreate(hwnd, reason)
        except Exception:
            logger.debug("ShutdownBlockReasonCreate failed", exc_info=True)

    def unblock_shutdown(self) -> None:
        hwnd = self._hwnd
        user32 = self._user32
        self._shutdown_block_reason = None
        if sys.platform != "win32" or not hwnd or user32 is None:
            return
        try:
            user32.ShutdownBlockReasonDestroy(hwnd)
        except Exception:
            logger.debug("ShutdownBlockReasonDestroy failed", exc_info=True)

    def bind_qt(self) -> None:
        if self._qt_bound:
            return
        try:
            from PyQt6.QtWidgets import QApplication
        except Exception:
            return
        app = QApplication.instance()
        if app is None:
            return
        try:
            app.commitDataRequest.connect(self._on_qt_commit_data)
            self._qt_bound = True
        except Exception:
            logger.debug("Qt commitDataRequest bind failed", exc_info=True)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        hwnd = self._hwnd
        user32 = self._user32
        if hwnd and user32 is not None:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None
        self._hwnd = None
        class_name = self._class_name
        hinstance = self._hinstance
        if user32 is not None and class_name:
            try:
                user32.UnregisterClassW(class_name, hinstance)
            except Exception:
                pass
        self._class_name = None
        kernel32 = self._kernel32
        handler = self._ctrl_handler_ref
        if kernel32 is not None and handler is not None:
            try:
                kernel32.SetConsoleCtrlHandler(handler, False)
            except Exception:
                pass
        self._ctrl_handler_ref = None

    def _on_qt_commit_data(self, _session: Any) -> None:
        self.notify_session_end()

    def _install_console_handler(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _handler(ctrl_type: int) -> bool:
            if int(ctrl_type) in (CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                self.notify_session_end()
                return True
            return False

        self._ctrl_handler_ref = handler_type(_handler)
        self._kernel32 = kernel32
        if not kernel32.SetConsoleCtrlHandler(self._ctrl_handler_ref, True):
            logger.debug("SetConsoleCtrlHandler failed")

    def _start_message_window(self) -> None:
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_message_window,
            name="SessionEndWatcher",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def _run_message_window(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32 = user32

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )
        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.DefWindowProcW.restype = LRESULT
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.ShutdownBlockReasonCreate.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        user32.ShutdownBlockReasonCreate.restype = wintypes.BOOL
        user32.ShutdownBlockReasonDestroy.argtypes = [wintypes.HWND]
        user32.ShutdownBlockReasonDestroy.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

        class_name = f"CVRSessionEndWatcher_{id(self):x}"
        self._class_name = class_name

        def _wnd_proc(hwnd, msg, wparam, lparam):  # noqa: ANN001
            msg_i = int(msg)
            if msg_i in (WM_QUERYENDSESSION, WM_ENDSESSION):
                self.notify_session_end()
                return 1
            if msg_i == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg_i == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = WNDPROC(_wnd_proc)

        class WNDCLASS(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        hinstance = kernel32.GetModuleHandleW(None)
        if hinstance is not None:
            hinstance = wintypes.HINSTANCE(hinstance)
        self._hinstance = hinstance
        wndclass = WNDCLASS()
        wndclass.lpfnWndProc = self._wndproc_ref
        wndclass.hInstance = hinstance
        wndclass.lpszClassName = class_name
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
        atom = user32.RegisterClassW(ctypes.byref(wndclass))
        if not atom:
            logger.debug("RegisterClassW failed: %s", ctypes.get_last_error())
            self._ready.set()
            return

        hwnd = user32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            class_name,
            "CVR Session End",
            WS_OVERLAPPED,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        self._hwnd = int(hwnd) if hwnd else None
        self._ready.set()
        if not hwnd:
            logger.debug("CreateWindowExW for session-end watcher failed")
            return

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
