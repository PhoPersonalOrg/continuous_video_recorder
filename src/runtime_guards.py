"""Shared crash, signal, atexit, and Windows session-end finalize guards."""
from __future__ import annotations

import atexit
import logging
import sys
import threading
from typing import Callable, Optional

from src.session_end import SessionEndWatcher

logger = logging.getLogger(__name__)


class RuntimeGuards:
    """Install last-chance finalize hooks for a running recorder process."""

    def __init__(self, finalize: Callable[[], None], *, name: str = "recorder") -> None:
        self._finalize = finalize
        self._name = name
        self._session = SessionEndWatcher(self._on_session_end)
        self._installed = False
        self._prev_excepthook = None
        self._prev_thread_hook = None

    @property
    def session_watcher(self) -> SessionEndWatcher:
        return self._session

    @property
    def session_ending(self) -> bool:
        return self._session.session_ending

    def install(self) -> None:
        if self._installed:
            return
        self._installed = True
        atexit.register(self._atexit_finalize)
        self._prev_excepthook = sys.excepthook
        sys.excepthook = self._excepthook
        if hasattr(threading, "excepthook"):
            self._prev_thread_hook = threading.excepthook
            threading.excepthook = self._thread_excepthook
        self._session.start()

    def uninstall(self) -> None:
        if not self._installed:
            return
        self._installed = False
        try:
            atexit.unregister(self._atexit_finalize)
        except Exception:
            pass
        if self._prev_excepthook is not None:
            sys.excepthook = self._prev_excepthook
        if self._prev_thread_hook is not None and hasattr(threading, "excepthook"):
            threading.excepthook = self._prev_thread_hook
        try:
            self._session.stop()
        except Exception:
            pass

    def bind_qt(self) -> None:
        self._session.bind_qt()

    def notify_session_end(self) -> None:
        self._session.notify_session_end()

    def _safe_finalize(self, reason: str) -> None:
        try:
            logger.info("Runtime guard finalize (%s / %s)", self._name, reason)
            self._finalize()
        except Exception:
            logger.exception("Runtime guard finalize failed (%s / %s)", self._name, reason)

    def _atexit_finalize(self) -> None:
        self._safe_finalize("atexit")

    def _on_session_end(self) -> None:
        self._session.block_shutdown("Finalizing recordings")
        try:
            self._safe_finalize("session_end")
        finally:
            self._session.unblock_shutdown()

    def _excepthook(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        self._safe_finalize("excepthook")
        hook = self._prev_excepthook or sys.__excepthook__
        hook(exc_type, exc, tb)

    def _thread_excepthook(self, args) -> None:  # noqa: ANN001
        self._safe_finalize("thread_excepthook")
        hook = self._prev_thread_hook
        if hook is not None:
            hook(args)
