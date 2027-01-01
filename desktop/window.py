"""The app's window."""

import logging
import time
from functools import partial
from typing import Dict, List, Optional, Tuple, Union

from keyring.errors import KeyringError
from PySide6.QtCore import QDateTime, QLocale, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from sync.engine import SyncResult
from sync.exceptions import LoginRequiredError
from sync.models import BookRecord
from sync.paths import logs_dir

from . import APP_NAME, REPO_URL, __version__, passwords, service, updater
from .autostart import AutostartError, set_autostart
from .dialogs import AccountDialog, FailedBooksDialog, FirstSyncDialog, choose_csv
from .service import GOODREADS, SITES, STORYGRAPH, Site, SyncRequest
from .storage import DAY, Account, Settings
from .worker import UpdateWorker, Worker

logger = logging.getLogger("sync.desktop")

CHECK_SCHEDULE_EVERY_MS = 10 * 60 * 1000
TEST_BOOKS = 5  # How many to copy in test mode

STORYGRAPH_EXPORT_LINK = (
    '<a href="https://app.thestorygraph.com/user-export">get a new export from StoryGraph</a>'
)

Outcome = Union[SyncResult, Exception]


class SiteRow:
    """One site on an account's card: whether we can get in, and a button."""

    def __init__(self, grid: QGridLayout, row: int, site: Site):
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.confirm = QPushButton("I've signed in")
        self.button = QPushButton()
        grid.addWidget(QLabel(site.name), row, 0)
        grid.addWidget(self.status, row, 1)
        grid.addWidget(self.confirm, row, 2)
        grid.addWidget(self.button, row, 3)


class AccountCard(QFrame):
    def __init__(self, account: Account):
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.account = account
        grid = QGridLayout(self)
        grid.setContentsMargins(16, 12, 16, 12)
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)

        self.name = QLabel()
        self.name.setTextFormat(Qt.TextFormat.PlainText)
        font = self.name.font()
        font.setBold(True)
        self.name.setFont(font)
        self.last_synced = QLabel()
        self.last_synced.setEnabled(False)
        self.edit = QPushButton("Edit…")
        heading = QHBoxLayout()
        heading.setSpacing(10)
        heading.addWidget(self.name)
        heading.addWidget(self.last_synced)
        heading.addStretch(1)
        grid.addLayout(heading, 0, 0, 1, 3)
        grid.addWidget(self.edit, 0, 3)
        self.rows = {site.key: SiteRow(grid, i, site) for i, site in enumerate(SITES, 1)}


class UpdateBanner(QFrame):
    """Offers a new version."""

    def __init__(self) -> None:
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.button = QPushButton("Update Now")
        layout = QHBoxLayout(self)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.button)
        self.hide()


class MainWindow(QMainWindow):
    # Title and message for a notification, for when the window is hidden
    notify = Signal(str, str)
    # The user closed the window and nothing needs it to keep running
    closed_for_good = Signal()
    # An update is waiting for the app to close
    quit_for_update = Signal()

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
        self._signing_in: Optional[Tuple[Account, Site]] = None
        self._syncing: Optional[Account] = None
        self._first_book_started = 0.0
        self._automatic = False
        self._told_about_hiding = False
        self._outcomes: List[Tuple[Account, Outcome]] = []
        self._update: Optional[updater.Update] = None
        self._updating = False
        self._last_update_check = 0.0
        self._asked_for_update_check = False

        self.worker = Worker(self)
        self.worker.stage.connect(self._on_stage)
        self.worker.progress.connect(self._on_progress)
        self.worker.sign_in_done.connect(self._on_sign_in_done)
        self.worker.account_started.connect(self._on_account_started)
        self.worker.account_done.connect(self._on_account_done)
        self.worker.sync_done.connect(self._on_sync_done)
        self.update_worker = UpdateWorker(self)
        self.update_worker.checked.connect(self._on_update_checked)
        self.update_worker.progress.connect(self._on_update_progress)
        self.update_worker.installing.connect(self.quit_for_update)
        self.update_worker.failed.connect(self._on_update_failed)

        self.setWindowTitle(APP_NAME)
        self.cards: Dict[str, AccountCard] = {}
        self._build()
        self._build_menus()
        self._rebuild_cards()

        self._schedule = QTimer(self)
        self._schedule.timeout.connect(self.do_scheduled_work)
        self._schedule.start(CHECK_SCHEDULE_EVERY_MS)

    # --- Layout ---------------------------------------------------------------------

    def _build(self) -> None:
        self.banner = UpdateBanner()
        self.banner.button.clicked.connect(self._update_clicked)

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

        self._card_layout = QVBoxLayout()
        self._card_layout.setContentsMargins(0, 0, 0, 0)
        self._card_layout.setSpacing(10)
        self.add_button = QPushButton("Add Account…")
        self.add_button.clicked.connect(self._add_account)
        card_list = QWidget()
        list_layout = QVBoxLayout(card_list)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(10)
        list_layout.addLayout(self._card_layout)
        list_layout.addWidget(self.add_button, alignment=Qt.AlignmentFlag.AlignLeft)
        list_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(card_list)
        scroll.setMinimumHeight(150)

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
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.message.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.message.setMinimumHeight(self.fontMetrics().lineSpacing() * 5)
        self.failed_button = QPushButton("Show Books That Weren't Copied")
        self.failed_button.clicked.connect(self._show_failed)

        self.auto_sync = QCheckBox("Sync automatically every day")
        self.auto_sync.setChecked(self.settings.auto_sync)
        self.auto_sync.toggled.connect(self._auto_sync_toggled)
        self.auto_sync.setEnabled(self._can_hide)
        auto_hint = QLabel("The app opens when you log in. A browser window appears while it syncs.")
        auto_hint.setIndent(24)
        auto_hint.setEnabled(False)

        layout = QVBoxLayout()
        layout.setContentsMargins(28, 20, 28, 20)
        layout.setSpacing(12)
        layout.addWidget(self.banner)
        layout.addWidget(title)
        layout.addWidget(intro)
        layout.addWidget(scroll, 1)
        layout.addWidget(_line())
        layout.addLayout(buttons)
        layout.addWidget(self.progress)
        layout.addWidget(self.message)
        layout.addWidget(self.failed_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.auto_sync)
        layout.addSpacing(-8)  # Keep the hint with its checkbox
        layout.addWidget(auto_hint)

        body = QWidget()
        body.setLayout(layout)
        self.setCentralWidget(body)
        self.setMinimumSize(600, 560)
        self.resize(600, 680)

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        self.sync_file_action = QAction("Sync from a Goodreads Export File…", self)
        self.sync_file_action.triggered.connect(self._sync_file_clicked)
        file_menu.addAction(self.sync_file_action)
        self.compare_action = QAction("Compare with StoryGraph Again…", self)
        self.compare_action.triggered.connect(self._compare_clicked)
        file_menu.addAction(self.compare_action)
        file_menu.addSeparator()
        # Not remembered when the app closes, so that it can't be left on by mistake
        self.test_mode = QAction(f"Test Mode: Stop After {TEST_BOOKS} Books", self)
        self.test_mode.setCheckable(True)
        self.test_mode.toggled.connect(lambda: self._show_message(""))
        file_menu.addAction(self.test_mode)

        help_menu = self.menuBar().addMenu("Help")
        self.check_updates_action = QAction("Check for Updates", self)
        self.check_updates_action.triggered.connect(self._check_for_updates_clicked)
        self.check_updates_action.setVisible(updater.can_update())
        help_menu.addAction(self.check_updates_action)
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

    def _rebuild_cards(self) -> None:
        while item := self._card_layout.takeAt(0):
            if item.widget():
                item.widget().deleteLater()
        self.cards = {}
        for account in self.settings.accounts:
            card = AccountCard(account)
            card.edit.clicked.connect(partial(self._edit_account, account))
            for site in SITES:
                row = card.rows[site.key]
                row.button.clicked.connect(partial(self._sign_in_clicked, account, site))
                row.confirm.clicked.connect(self.worker.confirm_sign_in)
            self.cards[account.id] = card
            self._card_layout.addWidget(card)
        self._refresh()

    def _refresh(self) -> None:
        """Make the window match what the app is doing."""
        busy = self.worker.busy or self._updating
        syncing = self.worker.busy and not self._signing_in

        for account in self.settings.accounts:
            self._refresh_card(self.cards[account.id], busy)

        ready = [account for account in self.settings.accounts if service.is_ready(account)]
        self.add_button.setEnabled(not busy)
        self.sync_button.setEnabled(bool(ready) and not busy)
        self.sync_button.setText(f"Sync {TEST_BOOKS} Books" if self.test_mode.isChecked() else "Sync Now")
        self.test_mode.setEnabled(not busy)
        self.sync_file_action.setEnabled(bool(self._accounts_for_file()) and not busy)
        self.compare_action.setEnabled(bool(self._accounts_to_compare()) and not busy)
        self.stop_button.setVisible(syncing)
        self.stop_button.setEnabled(True)
        self.progress.setVisible(syncing)
        self.failed_button.setVisible(bool(self._failed_books()) and not syncing)
        self.banner.button.setEnabled(not busy)
        if not busy and not self.message.text():
            if not self.settings.accounts:
                self.message.setText("Add an account to get started.")
            elif not ready:
                self.message.setText("Sign in to both sites to get started.")
            else:
                self.message.setText(
                    f"Test mode: syncing will stop after {TEST_BOOKS} books for each account."
                    if self.test_mode.isChecked() else "Ready to sync."
                )

    def _refresh_card(self, card: AccountCard, busy: bool) -> None:
        account = card.account
        card.name.setText(account.name)
        card.last_synced.setText(
            f"Last synced {_format_time(account.last_success)}" if account.last_success else ""
        )
        card.edit.setEnabled(not busy)
        for site in SITES:
            row = card.rows[site.key]
            waiting = self._signing_in == (account, site)
            signed_in = site.session_file(account).exists()
            if waiting:
                row.status.setText(
                    "Sign in using the browser window that opens. If it offers to keep you "
                    "signed in, say yes."
                )
                row.button.setText("Cancel")
            elif site.key in account.needs_sign_in:
                row.status.setText("Needs you to sign in")
                row.button.setText("Sign In")
            elif signed_in:
                row.status.setText("✓ Signed in")
                row.button.setText("Sign In Again")
            elif site.key in account.saved_passwords:
                row.status.setText("✓ Password saved")
                row.button.setText("Sign In")
            else:
                row.status.setText("Not signed in")
                row.button.setText("Sign In")
            row.confirm.setVisible(waiting)
            row.button.setEnabled(waiting or not busy)

    def _show_message(self, text: str) -> None:
        self.message.setText(text)
        self._refresh()

    # --- Accounts ---------------------------------------------------------------------

    def _add_account(self) -> None:
        dialog = AccountDialog(self, None, [a.name for a in self.settings.accounts])
        if dialog.exec():
            account = self.settings.add_account(dialog.name.text().strip())
            self._save_logins(account, dialog)

    def _edit_account(self, account: Account) -> None:
        others = [a.name for a in self.settings.accounts if a is not account]
        dialog = AccountDialog(self, account, others)
        if dialog.exec():
            account.name = dialog.name.text().strip()
            self._save_logins(account, dialog)
        elif dialog.remove_requested:
            self.settings.accounts.remove(account)
            self.settings.save()
            service.forget_account(account)
            self._outcomes = []
            self.message.clear()
            self._rebuild_cards()

    def _save_logins(self, account: Account, dialog: AccountDialog) -> None:
        try:
            for site in SITES:
                service.set_login(account, site, *dialog.logins[site.key].values)
        except KeyringError as e:
            logger.exception(f"Could not save a password: {e}")
            QMessageBox.warning(
                self,
                APP_NAME,
                f"Couldn't save the password in {passwords.STORE_NAME}. "
                "You can still click Sign In to use a browser window instead.",
            )
        self.settings.save()
        self.message.clear()
        self._rebuild_cards()

    # --- Signing in -------------------------------------------------------------------

    def _sign_in_clicked(self, account: Account, site: Site) -> None:
        if self._signing_in:
            self.worker.stop()
            return
        self._signing_in = (account, site)
        self.message.clear()
        self.worker.sign_in(account, site)
        self._refresh()

    def _on_sign_in_done(
        self, account: Account, site: Site, outcome: Union[bool, Exception]
    ) -> None:
        self._signing_in = None
        self.worker.wait(30)  # It has reported back, so this is only a moment
        if isinstance(outcome, Exception):
            self._show_message(service.explain(outcome))
            return
        if outcome:
            if site.key in account.needs_sign_in:
                account.needs_sign_in.remove(site.key)
                self.settings.save()
            self.show()
            self.raise_()
            self.activateWindow()
        self._show_message("")

    # --- Syncing ------------------------------------------------------------------------

    def _sync_clicked(self) -> None:
        self._start_sync([SyncRequest(a) for a in self.settings.accounts if service.is_ready(a)])

    def _accounts_for_file(self) -> List[Account]:
        return [a for a in self.settings.accounts if service.is_connected(a, STORYGRAPH)]

    def _sync_file_clicked(self) -> None:
        account = self._ask_whose(self._accounts_for_file(), "Whose export is it?")
        if account is None:
            return
        path = choose_csv(self, f"Choose the Goodreads export for {account.name}")
        if path:
            self._start_sync([SyncRequest(account, goodreads_csv=path)])

    def _accounts_to_compare(self) -> List[Account]:
        return [
            a for a in self.settings.accounts if service.is_ready(a) and service.has_synced_before(a)
        ]

    def _compare_clicked(self) -> None:
        """Check every book again, for when the two sites have drifted apart."""
        account = self._ask_whose(self._accounts_to_compare(), "Whose books do you want to compare?")
        if account is None:
            return
        answer = QMessageBox.information(
            self,
            "Compare with StoryGraph",
            "This finds books that are missing from StoryGraph or further along on Goodreads, and "
            f"updates them.<br><br>First, {STORYGRAPH_EXPORT_LINK}. An old one won't do. "
            "Then click OK and choose the file.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Ok:
            return
        path = choose_csv(self, f"Choose the StoryGraph export for {account.name}")
        if path:
            self._start_sync(
                [SyncRequest(account, first_sync=service.FirstSync.COMPARE, storygraph_csv=path)]
            )

    def _ask_whose(self, accounts: List[Account], question: str) -> Optional[Account]:
        """Choose an account, without asking if there's only one."""
        if len(accounts) == 1:
            return accounts[0]
        names = [a.name for a in accounts]
        name, ok = QInputDialog.getItem(self, APP_NAME, question, names, 0, False)
        return accounts[names.index(name)] if ok else None

    def do_scheduled_work(self) -> None:
        """Start an automatic sync or look for updates, if it's time to."""
        now = time.time()
        if updater.can_update() and now - self._last_update_check >= DAY:
            self._check_for_updates()
        if not self.settings.auto_sync or self.worker.busy or self._updating:
            return
        due = [
            SyncRequest(a) for a in self.settings.accounts
            if service.is_ready(a) and service.has_synced_before(a) and a.is_sync_due(now)
        ]
        if due:
            logger.info(f"Starting the daily sync for {len(due)} accounts")
            self._start_sync(due, automatic=True)

    def _start_sync(self, requests: List[SyncRequest], automatic: bool = False) -> None:
        for request in requests:
            if request.first_sync is None and not service.has_synced_before(request.account):
                dialog = FirstSyncDialog(self, request.account)
                if not dialog.exec():
                    return
                request.first_sync = dialog.choice
                request.storygraph_csv = dialog.storygraph_csv

            if self.test_mode.isChecked() and not automatic:
                request.max_books = TEST_BOOKS

        self._automatic = automatic
        self._outcomes = []
        self.worker.sync(requests)
        self._refresh()

    def _stop_clicked(self) -> None:
        self.worker.stop()
        self.stop_button.setEnabled(False)
        self.message.setText("Stopping after this step…")

    def _on_account_started(self, account: Account) -> None:
        self._syncing = account
        account.last_attempt = time.time()
        self.settings.save()
        self.progress.setRange(0, 0)

    def _on_stage(self, text: str) -> None:
        self.message.setText(self._with_name(self._syncing, text))

    def _with_name(self, account: Optional[Account], text: str) -> str:
        """Say whose books we mean, if it could be more than one person's."""
        return f"{account.name}: {text}" if account and len(self.settings.accounts) > 1 else text

    def _on_progress(self, position: int, total: int, title: str) -> None:
        if position == 1:
            self._first_book_started = time.monotonic()
        self.progress.setRange(0, total)
        self.progress.setValue(position - 1)
        text = self._with_name(self._syncing, f"Copying book {position} of {total}: {title}")
        if position > 3:
            each = (time.monotonic() - self._first_book_started) / (position - 1)
            text += f"\n{_describe_time_left(each * (total - position + 1))}"
        text += (
            "\nYou can use other windows, but don't close or minimize the browser window "
            "that's doing the copying."
        )
        if total > 20:
            text += " Keep your computer awake. You can stop at any time and carry on later."
        if self.stop_button.isEnabled():
            self.message.setText(text)

    def _on_account_done(self, account: Account, outcome: Outcome) -> None:
        self._outcomes.append((account, outcome))
        if isinstance(outcome, SyncResult) and not outcome.stopped:
            account.last_success = account.last_attempt
        elif isinstance(outcome, LoginRequiredError):
            site = GOODREADS if outcome.service == GOODREADS.name else STORYGRAPH
            if site.key not in account.needs_sign_in:
                account.needs_sign_in.append(site.key)
        self.settings.save()

    def _on_sync_done(self) -> None:
        self._syncing = None
        self.worker.wait(30)  # It has reported back, so this is only a moment
        testing = self.test_mode.isChecked() and not self._automatic
        message = "\n".join(
            self._with_name(account, describe_outcome(outcome, testing)) for account, outcome in self._outcomes
        )
        self._show_message(message)
        if self.isHidden() and any(self._is_news(outcome) for _, outcome in self._outcomes):
            finished = all(isinstance(outcome, SyncResult) for _, outcome in self._outcomes)
            self.notify.emit("Sync finished" if finished else "Sync didn't finish", message)

    def _is_news(self, outcome: Outcome) -> bool:
        """Whether an outcome is worth a notification."""
        if isinstance(outcome, SyncResult):
            return bool(outcome.synced or outcome.failed)
        # An automatic sync that couldn't connect will try again by itself
        return isinstance(outcome, LoginRequiredError) or not self._automatic

    def _failed_books(self) -> List[Tuple[BookRecord, str]]:
        return [
            failure for _, outcome in self._outcomes if isinstance(outcome, SyncResult)
            for failure in outcome.failed
        ]

    def _show_failed(self) -> None:
        FailedBooksDialog(self, self._failed_books()).exec()

    # --- Updating -----------------------------------------------------------------------

    def _check_for_updates_clicked(self) -> None:
        self._asked_for_update_check = True
        self._check_for_updates()

    def _check_for_updates(self) -> None:
        if not self.update_worker.busy:
            self._last_update_check = time.time()
            self.update_worker.check()

    def _on_update_checked(self, outcome: Union[updater.Update, Exception, None]) -> None:
        asked, self._asked_for_update_check = self._asked_for_update_check, False
        if isinstance(outcome, updater.Update):
            is_new = outcome != self._update
            self._update = outcome
            self.banner.text.setText(f"Version {outcome.version} is ready to install.")
            self.banner.button.setText("Update Now")
            self.banner.show()
            if is_new and self.isHidden():
                self.notify.emit(
                    "Update available", f"Click here, then Update Now to get version {outcome.version}."
                )
        elif asked:
            QMessageBox.information(
                self,
                APP_NAME,
                "Couldn't check for updates. Check your internet connection, then try again."
                if outcome else f"You have the latest version, {__version__}.",
            )
        self._refresh()

    def _update_clicked(self) -> None:
        self._updating = True
        self.banner.text.setText("Downloading the update…")
        self.update_worker.install(self._update)
        self._refresh()

    def _on_update_progress(self, percent: int) -> None:
        self.banner.text.setText(
            f"Downloading the update… {percent}%" if percent < 100
            else "Installing the update. The app will close and open again."
        )

    def _on_update_failed(self, error: Exception) -> None:
        self._updating = False
        self.banner.text.setText(
            str(error) if isinstance(error, updater.UpdateError)
            else "Couldn't download the update. Check your internet connection, then try again."
        )
        self.banner.button.setText("Try Again")
        self._refresh()

    def show_update_was_blocked(self) -> None:
        """Explain why the old version is still here."""
        QMessageBox.warning(
            self,
            APP_NAME,
            "Your Mac didn't let the app replace itself, so you still have the old version.\n\n"
            "Go to System Settings > Privacy & Security > App Management, turn on "
            f"{APP_NAME}, then update again.",
        )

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


def describe_outcome(outcome: Outcome, testing: bool = False) -> str:
    """Sum up how a sync went in a sentence or two."""
    if isinstance(outcome, Exception):
        return service.explain(outcome)
    if not outcome.synced and not outcome.failed and not outcome.skipped:
        return "Stopped." if outcome.stopped else "StoryGraph is already up to date."
    parts = [f"{_count(outcome.synced)} copied to StoryGraph."]
    if outcome.failed:
        parts.append(f"{_count(len(outcome.failed))} couldn't be copied.")
    if outcome.stopped and testing:
        parts.append("To copy the rest, untick Test Mode in the File menu, then click Sync Now.")
    elif outcome.stopped:
        parts.append("Click Sync Now to carry on with the rest.")
    elif outcome.skipped:
        parts.append(f"{_count(outcome.skipped)} didn't load and will be tried again next time.")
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


def _format_time(timestamp: float) -> str:
    when = QDateTime.fromSecsSinceEpoch(int(timestamp))
    return QLocale().toString(when, QLocale.FormatType.ShortFormat)


def _line() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line
