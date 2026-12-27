"""Runs sign-ins and syncs on a background thread so the window stays responsive."""

import logging
import time
from threading import Event, Thread
from typing import Callable, Optional

from PySide6.QtCore import QObject, Signal

from . import service

logger = logging.getLogger("sync.desktop")


class Worker(QObject):
    """Does one job at a time. Signals arrive on the thread that created the worker."""

    stage = Signal(str)
    progress = Signal(int, int, str)  # position, total, title
    sign_in_done = Signal(object, bool)  # site, whether they signed in
    sync_done = Signal(object)  # SyncResult
    failed = Signal(object)  # the exception

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._thread: Optional[Thread] = None
        self._stop = Event()
        self._confirmed = Event()

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def sign_in(self, site: service.Site) -> None:
        def job() -> None:
            signed_in = service.sign_in(
                site,
                confirmed=self._confirmed,
                cancelled=self._stop,
                on_download=lambda: self.stage.emit(
                    "Downloading a browser to work with. This only happens once…"
                ),
            )
            self.sign_in_done.emit(site, signed_in)

        self._start(job)

    def confirm_sign_in(self) -> None:
        self._confirmed.set()

    def sync(self, request: service.SyncRequest) -> None:
        def job() -> None:
            self.sync_done.emit(service.run_sync(
                request,
                on_stage=self.stage.emit,
                on_progress=self.progress.emit,
                should_stop=self._stop.is_set,
            ))

        self._start(job)

    def stop(self) -> None:
        self._stop.set()

    def wait(self, seconds: float) -> None:
        """Give the current job a chance to finish."""
        if self._thread:
            self._thread.join(seconds)

    def _start(self, job: Callable[[], None]) -> None:
        if self._thread:
            self._thread.join()  # The last job has reported back, so this is only a moment
        self._stop.clear()
        self._confirmed.clear()
        self._thread = Thread(target=self._run, args=(job,), daemon=True)
        self._thread.start()

    def _run(self, job: Callable[[], None]) -> None:
        started = time.monotonic()
        try:
            job()
        except Exception as e:
            logger.exception(f"Failed after {time.monotonic() - started:.0f}s: {e}")
            self.failed.emit(e)
