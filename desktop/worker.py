"""Runs slow jobs on background threads so the window stays responsive."""

import logging
from pathlib import Path
from threading import Event, Thread
from typing import Callable, List, Optional

from PySide6.QtCore import QObject, Signal

from . import service, updater
from .storage import Account

logger = logging.getLogger("sync.desktop")


class Background(QObject):
    """Does one job at a time. Signals arrive on the thread that created this object."""

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._thread: Optional[Thread] = None

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, seconds: Optional[float] = None) -> None:
        """Give the current job a chance to finish."""
        if self._thread:
            self._thread.join(seconds)

    def _start(self, job: Callable[[], None]) -> None:
        self.wait()  # The last job has reported back, so this is only a moment
        self._thread = Thread(target=job, daemon=True)
        self._thread.start()


class Worker(Background):
    """Signs in and syncs."""

    stage = Signal(str)
    progress = Signal(int, int, str)  # position, total, title
    sign_in_done = Signal(object, object, object)  # account, site, True/False or an exception
    account_started = Signal(object)  # account
    account_done = Signal(object, object)  # account, SyncResult or an exception
    sync_done = Signal()

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._stop = Event()
        self._confirmed = Event()

    def sign_in(self, account: Account, site: service.Site) -> None:
        def job() -> None:
            try:
                outcome = service.sign_in(
                    account,
                    site,
                    confirmed=self._confirmed,
                    cancelled=self._stop,
                    on_download=lambda: self.stage.emit(
                        "Downloading a browser to work with. This only happens once…"
                    ),
                )
            except Exception as e:
                logger.exception(f"Signing in failed: {e}")
                outcome = e
            self.sign_in_done.emit(account, site, outcome)

        self._stop.clear()
        self._confirmed.clear()
        self._start(job)

    def confirm_sign_in(self) -> None:
        self._confirmed.set()

    def sync(self, requests: List[service.SyncRequest]) -> None:
        """Sync several accounts in turn. A problem with one doesn't stop the others."""

        def job() -> None:
            for request in requests:
                if self._stop.is_set():
                    break
                self.account_started.emit(request.account)
                try:
                    outcome = service.run_sync(
                        request,
                        on_stage=self.stage.emit,
                        on_progress=self.progress.emit,
                        should_stop=self._stop.is_set,
                    )
                except Exception as e:
                    logger.exception(f"Sync failed: {e}")
                    outcome = e
                self.account_done.emit(request.account, outcome)
            self.sync_done.emit()

        self._stop.clear()
        self._start(job)

    def stop(self) -> None:
        self._stop.set()


class UpdateWorker(Background):
    """Checks for new versions and installs them."""

    checked = Signal(object)  # Update, None if there isn't one, or an exception
    progress = Signal(int)  # Percent downloaded
    installing = Signal()  # The app must quit now
    failed = Signal(object)  # the exception

    def check(self) -> None:
        def job() -> None:
            try:
                outcome = updater.find_update()
            except Exception as e:
                logger.info(f"Could not check for updates: {e}")
                outcome = e
            self.checked.emit(outcome)

        self._start(job)

    def install(self, update: updater.Update) -> None:
        def job() -> None:
            try:
                installer: Path = updater.download(update, self.progress.emit)
                updater.install(installer)
            except Exception as e:
                logger.exception(f"Updating failed: {e}")
                self.failed.emit(e)
            else:
                self.installing.emit()

        self._start(job)
