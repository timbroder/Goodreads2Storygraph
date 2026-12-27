"""The app's window."""

import logging
import time
from functools import partial
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QDateTime, QLocale, QStandardPaths, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from sync.engine import SyncResult
from sync.exceptions import LoginRequiredError
from sync.models import BookRecord
from sync.paths import logs_dir

from . import APP_NAME, REPO_URL, __version__, service
from .autostart import AutostartError, set_autostart
from .service import GOODREADS, SITES, STORYGRAPH, FirstSync, Site, SyncRequest
from .storage import Settings
from .worker import Worker

logger = logging.getLogger("sync.desktop")

CHECK_SCHEDULE_EVERY_MS = 10 * 60 * 1000


class SiteRow:
    """One line of the window: a site, whether we're signed in, and a button."""

    def __init__(self, grid: QGridLayout, row: int, site: Site):
        self.name = QLabel(f"<b>{site.name}</b>")
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.confirm = QPushButton("I've signed in")
        self.confirm.hide()
        self.button = QPushButton()
        grid.addWidget(self.name, row, 0)
        grid.addWidget(self.status, row, 1)
        grid.addWidget(self.confirm, row, 2)
        grid.addWidget(self.button, row, 3)


class MainWindow(QMainWindow):
    # Title and message for a notification, for when the window is hidden
    notify = Signal(str, str)
    # The user closed the window and nothing needs it to keep running
    closed_for_good = Signal()

    def __init__(self, settings: Settings, can_hide: bool):
        """
        Args:
            settings: The user's settings
            can_hide: Whether there is a tray icon to bring the window back with
        """
        super().__init__()
        self.settings = settings
        self.quitting = False
        self._can_hide = can_hide
        self._signing_in: Optional[Site] = None
        self._sync_started = 0.0
        self._first_book_started = 0.0
        self._automatic = False
        self._told_about_hiding = False
        self._failed: List[Tuple[BookRecord, str]] = []

        self.worker = Worker(self)
        self.worker.stage.connect(self._on_stage)
        self.worker.progress.connect(self._on_progress)
        self.worker.sign_in_done.connect(self._on_sign_in_done)
        self.worker.sync_done.connect(self._on_sync_done)
        self.worker.failed.connect(self._on_failed)

        self.setWindowTitle(APP_NAME)
        self._build()
        self._build_menus()
        self._refresh()

        self._schedule = QTimer(self)
        self._schedule.timeout.connect(self.sync_if_due)
        self._schedule.start(CHECK_SCHEDULE_EVERY_MS)

    # --- Layout ---------------------------------------------------------------------

    def _build(self) -> None:
        title = QLabel(APP_NAME)
        font = title.font()
        font.setPointSizeF(font.pointSizeF() * 1.7)
        font.setBold(True)
        title.setFont(font)
        intro = QLabel(
            "Copies your Goodreads books to StoryGraph, then keeps StoryGraph up to date "
            "as you read. Nothing on Goodreads is changed."
        )
        intro.setWordWrap(True)

        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        self.rows: Dict[str, SiteRow] = {}
        for i, site in enumerate(SITES):
            row = SiteRow(grid, i, site)
            row.button.clicked.connect(partial(self._sign_in_clicked, site))
            row.confirm.clicked.connect(self.worker.confirm_sign_in)
            self.rows[site.key] = row

        self.sync_button = QPushButton("Sync Now")
        self.sync_button.setDefault(True)
        self.sync_button.setMinimumHeight(38)
        self.sync_button.clicked.connect(self._sync_clicked)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setMinimumHeight(38)
        self.stop_button.clicked.connect(self._stop_clicked)
        buttons = QHBoxLayout()
        buttons.addWidget(self.sync_button, 1)
        buttons.addWidget(self.stop_button)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.message.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.message.setMinimumHeight(self.fontMetrics().lineSpacing() * 3)
        self.failed_button = QPushButton("Show Books That Weren't Copied")
        self.failed_button.clicked.connect(self._show_failed)

        self.auto_sync = QCheckBox("Sync automatically every day")
        self.auto_sync.setChecked(self.settings.auto_sync)
        self.auto_sync.toggled.connect(self._auto_sync_toggled)
        self.auto_sync.setEnabled(self._can_hide)
        auto_hint = QLabel("Opens in the background when you log in to your computer.")
        auto_hint.setIndent(24)
        auto_hint.setEnabled(False)

        layout = QVBoxLayout()
        layout.setContentsMargins(28, 24, 28, 20)
        layout.setSpacing(12)
        layout.addWidget(title)
        layout.addWidget(intro)
        layout.addWidget(_line())
        layout.addLayout(grid)
        layout.addWidget(_line())
        layout.addLayout(buttons)
        layout.addWidget(self.progress)
        layout.addWidget(self.message)
        layout.addWidget(self.failed_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
        layout.addWidget(self.auto_sync)
        layout.addSpacing(-8)  # Keep the hint with its checkbox
        layout.addWidget(auto_hint)

        body = QWidget()
        body.setLayout(layout)
        self.setCentralWidget(body)
        self.setMinimumSize(560, 500)  # Room for everything that can appear

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        self.sync_file_action = QAction("Sync from a Goodreads Export File…", self)
        self.sync_file_action.triggered.connect(self._sync_file_clicked)
        file_menu.addAction(self.sync_file_action)
        self.start_over_action = QAction("Start Over…", self)
        self.start_over_action.triggered.connect(self._start_over)
        file_menu.addAction(self.start_over_action)

        help_menu = self.menuBar().addMenu("Help")
        show_browser = QAction("Show the Browser While Syncing", self)
        show_browser.setCheckable(True)
        show_browser.setChecked(self.settings.show_browser)
        show_browser.toggled.connect(self._show_browser_toggled)
        help_menu.addAction(show_browser)
        logs = QAction("Open Logs Folder", self)
        logs.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(logs_dir().resolve())))
        )
        help_menu.addAction(logs)
        report = QAction("Report a Problem", self)
        report.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(f"{REPO_URL}/issues")))
        help_menu.addAction(report)
        about = QAction(f"About {APP_NAME}", self)
        about.setMenuRole(QAction.MenuRole.AboutRole)
        about.triggered.connect(self._show_about)
        help_menu.addAction(about)

    def _is_connected(self, site: Site) -> bool:
        return site.session_file.exists() and site.key not in self.settings.signed_out

    @property
    def _ready(self) -> bool:
        return all(self._is_connected(site) for site in SITES)

    def _refresh(self) -> None:
        """Make the window match what the app is doing."""
        busy = self.worker.busy
        syncing = busy and not self._signing_in

        for site in SITES:
            row = self.rows[site.key]
            connected = self._is_connected(site)
            waiting = self._signing_in is site
            if waiting:
                row.status.setText(
                    "Sign in using the browser window that opens. If it offers to keep you "
                    "signed in, say yes."
                )
                row.button.setText("Cancel")
            elif connected:
                row.status.setText("✓ Signed in")
                row.button.setText("Sign In Again")
            else:
                signed_out = site.key in self.settings.signed_out
                row.status.setText("Signed out" if signed_out else "Not signed in")
                row.button.setText("Sign In")
            row.confirm.setVisible(waiting)
            row.button.setEnabled(waiting or not busy)

        self.sync_button.setEnabled(self._ready and not busy)
        self.sync_file_action.setEnabled(self._is_connected(STORYGRAPH) and not busy)
        self.start_over_action.setEnabled(not busy)
        self.stop_button.setVisible(syncing)
        self.stop_button.setEnabled(True)
        self.progress.setVisible(syncing)
        self.failed_button.setVisible(bool(self._failed) and not syncing)
        if not busy and not self.message.text():
            self.message.setText(self._resting_message())

    def _resting_message(self) -> str:
        if not self._ready:
            return "Sign in to both sites to get started."
        if self.settings.last_success:
            when = QDateTime.fromSecsSinceEpoch(int(self.settings.last_success))
            return f"Last synced {QLocale().toString(when, QLocale.FormatType.ShortFormat)}."
        return "Ready to sync."

    # --- Signing in -------------------------------------------------------------------

    def _sign_in_clicked(self, site: Site) -> None:
        if self._signing_in:
            self.worker.stop()
            return
        self._signing_in = site
        self.message.clear()
        self.worker.sign_in(site)
        self._refresh()

    def _on_sign_in_done(self, site: Site, signed_in: bool) -> None:
        if signed_in and site.key in self.settings.signed_out:
            self.settings.signed_out.remove(site.key)
            self.settings.save()
        self._finish_job("")
        if signed_in:
            self.show()
            self.raise_()
            self.activateWindow()

    # --- Syncing ------------------------------------------------------------------------

    def _sync_clicked(self) -> None:
        self._start_sync(SyncRequest())

    def _sync_file_clicked(self) -> None:
        path = _choose_csv(self, "Choose your Goodreads export")
        if path:
            self._start_sync(SyncRequest(goodreads_csv=path))

    def sync_if_due(self) -> None:
        """Start an automatic sync if it's time for one."""
        if (
            not self.worker.busy
            and self._ready
            and service.has_synced_before()
            and self.settings.is_sync_due(time.time())
        ):
            logger.info("Starting the daily sync")
            self._start_sync(SyncRequest(), automatic=True)

    def _start_sync(self, request: SyncRequest, automatic: bool = False) -> None:
        if not service.has_synced_before():
            dialog = FirstSyncDialog(self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            request.first_sync = dialog.choice
            request.storygraph_csv = dialog.storygraph_csv

        request.show_browser = self.settings.show_browser
        self._automatic = automatic
        self._failed = []
        self._sync_started = self.settings.last_attempt = time.time()
        self.settings.save()
        self.progress.setRange(0, 0)
        self.worker.sync(request)
        self._refresh()

    def _stop_clicked(self) -> None:
        self.worker.stop()
        self.stop_button.setEnabled(False)
        self.message.setText("Stopping after this step…")

    def _on_stage(self, text: str) -> None:
        self.message.setText(text)

    def _on_progress(self, position: int, total: int, title: str) -> None:
        if position == 1:
            self._first_book_started = time.monotonic()
        self.progress.setRange(0, total)
        self.progress.setValue(position - 1)
        text = f"Copying book {position} of {total}: {title}"
        if position > 3:
            each = (time.monotonic() - self._first_book_started) / (position - 1)
            text += f"\n{_describe_time_left(each * (total - position + 1))}"
        if total > 20:
            text += (
                " You can stop at any time and carry on later. "
                "Keep your computer awake while this runs."
            )
        if self.stop_button.isEnabled():
            self.message.setText(text)

    def _on_sync_done(self, result: SyncResult) -> None:
        self._failed = result.failed
        if not result.stopped:
            self.settings.last_success = self._sync_started
            self.settings.save()
        message = describe_result(result)
        self._finish_job(message)
        if self.isHidden() and (result.synced or result.failed):
            self.notify.emit("Sync finished", message)

    def _on_failed(self, error: Exception) -> None:
        if isinstance(error, LoginRequiredError):
            site = GOODREADS if error.service == GOODREADS.name else STORYGRAPH
            if site.key not in self.settings.signed_out:
                self.settings.signed_out.append(site.key)
                self.settings.save()
        message = service.explain(error)
        needs_user = isinstance(error, LoginRequiredError)
        self._finish_job(message)
        # An automatic sync that couldn't connect will try again by itself
        if self.isHidden() and (needs_user or not self._automatic):
            self.notify.emit("Sync didn't finish", message)

    def _finish_job(self, message: str) -> None:
        self._signing_in = None
        self.worker.wait(30)  # It has reported back, so this is only a moment
        self.message.setText(message)
        self._refresh()

    def _show_failed(self) -> None:
        FailedBooksDialog(self, self._failed).exec()

    # --- Settings -------------------------------------------------------------------------

    def _auto_sync_toggled(self, enabled: bool) -> None:
        try:
            set_autostart(enabled)
        except (AutostartError, OSError) as e:
            logger.warning(f"Could not change opening at login: {e}")
            self.auto_sync.blockSignals(True)
            self.auto_sync.setChecked(self.settings.auto_sync)
            self.auto_sync.blockSignals(False)
            text = str(e) if isinstance(e, AutostartError) else (
                "Couldn't change whether the app opens when you log in."
            )
            QMessageBox.warning(self, APP_NAME, text)
            return
        self.settings.auto_sync = enabled
        self.settings.save()

    def _show_browser_toggled(self, enabled: bool) -> None:
        self.settings.show_browser = enabled
        self.settings.save()

    def _start_over(self) -> None:
        answer = QMessageBox.question(
            self,
            "Start over?",
            "This signs you out of both sites and forgets which books have been copied. "
            "Your books on Goodreads and StoryGraph are not changed.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Ok:
            return
        for path in [site.session_file for site in SITES] + [service.history_file()]:
            path.unlink(missing_ok=True)
        self.settings.signed_out = []
        self.settings.last_attempt = self.settings.last_success = 0
        self.settings.save()
        self._failed = []
        self.message.clear()
        self._refresh()

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<b>{APP_NAME}</b> {__version__}<br><br>"
            "Not affiliated with Goodreads, Amazon or The StoryGraph.<br>"
            f'<a href="{REPO_URL}">Project page</a>',
        )

    # --- Closing ----------------------------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        syncing = self.worker.busy and not self._signing_in
        if self.quitting or not self._can_hide or not (syncing or self.settings.auto_sync):
            event.accept()
            self.closed_for_good.emit()
            return
        event.ignore()
        self.hide()
        if not self._told_about_hiding:
            self._told_about_hiding = True
            self.notify.emit(
                "Still running",
                "The sync is carrying on in the background." if syncing
                else "Your books will keep syncing every day.",
            )


class FirstSyncDialog(QDialog):
    """Asks what's already on StoryGraph, so books aren't copied twice."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Before your first sync")
        self.storygraph_csv: Optional[str] = None

        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        question = QLabel("<b>Which books are already in your StoryGraph library?</b>")
        layout.addWidget(question)

        self._options: Dict[FirstSync, QRadioButton] = {}
        self._add_option(
            layout, FirstSync.COPY_ALL, "None of them",
            "Copies everything. Allow around half a minute per book; you can stop and "
            "carry on whenever you like.",
        )
        self._add_option(
            layout, FirstSync.ONLY_NEW, "All of them",
            "Leaves what's there alone and only copies changes you make on Goodreads from now on.",
        )
        self._add_option(
            layout, FirstSync.COMPARE, "Some of them",
            "Copies only the missing books. To find them, the app needs your StoryGraph export: "
            '<a href="https://app.thestorygraph.com/user-export">get it from StoryGraph</a>, '
            "then choose the file here.",
        )

        self._file_button = QPushButton("Choose StoryGraph Export…")
        self._file_button.clicked.connect(self._choose_file)
        file_row = QHBoxLayout()
        file_row.setContentsMargins(24, 0, 0, 0)
        file_row.addWidget(self._file_button)
        self._file_name = QLabel()
        file_row.addWidget(self._file_name, 1)
        layout.addLayout(file_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._start = buttons.addButton("Start Sync", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addSpacing(8)
        layout.addWidget(buttons)
        self.setMinimumWidth(500)
        self._refresh()

    @property
    def choice(self) -> Optional[FirstSync]:
        return next((c for c, button in self._options.items() if button.isChecked()), None)

    def _add_option(self, layout: QVBoxLayout, choice: FirstSync, label: str, hint: str) -> None:
        button = QRadioButton(label)
        button.toggled.connect(self._refresh)
        self._options[choice] = button
        description = QLabel(hint)
        description.setWordWrap(True)
        description.setIndent(24)
        description.setOpenExternalLinks(True)
        layout.addSpacing(6)
        layout.addWidget(button)
        layout.addWidget(description)

    def _choose_file(self) -> None:
        path = _choose_csv(self, "Choose your StoryGraph export")
        if path:
            self.storygraph_csv = path
            self._file_name.setText(Path(path).name)
            self._refresh()

    def _refresh(self) -> None:
        if not hasattr(self, "_start"):
            return  # Still being built
        comparing = self.choice is FirstSync.COMPARE
        self._file_button.setEnabled(comparing)
        self._start.setEnabled(
            self.choice is not None and (not comparing or self.storygraph_csv is not None)
        )


class FailedBooksDialog(QDialog):
    def __init__(self, parent: QWidget, failed: List[Tuple[BookRecord, str]]):
        super().__init__(parent)
        self.setWindowTitle("Books that weren't copied")
        layout = QVBoxLayout(self)
        intro = QLabel(
            "You can add these to StoryGraph yourself. The app will also try them again the "
            "next few times you sync."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        books = QListWidget()
        for book, reason in failed:
            why = "couldn't find it on StoryGraph" if reason == "not found" else "StoryGraph had a problem"
            books.addItem(f"{book.title} by {book.author} ({why})")
        layout.addWidget(books)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(520, 360)


def describe_result(result: SyncResult) -> str:
    """Sum up a finished sync in a sentence or two."""
    if not result.synced and not result.failed and not result.skipped:
        return "Stopped." if result.stopped else "StoryGraph is already up to date."
    parts = [f"{_count(result.synced)} copied to StoryGraph."]
    if result.failed:
        parts.append(f"{_count(len(result.failed))} couldn't be copied.")
    if result.stopped:
        parts.append("Click Sync Now to carry on with the rest.")
    elif result.skipped:
        parts.append(f"{_count(result.skipped)} didn't load and will be tried again next time.")
    return " ".join(parts)


def _count(books: int) -> str:
    return "1 book" if books == 1 else f"{books} books"


def _describe_time_left(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return "Less than a minute left."
    if minutes < 60:
        return f"About {minutes} minute{'' if minutes == 1 else 's'} left."
    hours = round(minutes / 60)
    return f"About {hours} hour{'' if hours == 1 else 's'} left."


def _choose_csv(parent: QWidget, title: str) -> str:
    downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    path, _ = QFileDialog.getOpenFileName(parent, title, downloads, "Export files (*.csv)")
    return path


def _line() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line
