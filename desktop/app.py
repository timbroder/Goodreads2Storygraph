"""Starts the desktop app."""

import argparse
import hashlib
import logging
import sys
import traceback
from pathlib import Path
from typing import List, Optional

import requests
from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from sync.logging_setup import setup_logging
from sync.paths import data_root

from . import APP_NAME, __version__, passwords, updater
from .autostart import set_autostart
from .browsers import use_private_browser_folder
from .service import forget_logins
from .storage import Account, Settings, prepare_data_dir, remove_old_files
from .window import MainWindow

logger = logging.getLogger("sync.desktop")

ICON = Path(__file__).parent / "assets" / "icon.png"


class App(QApplication):
    """The application, which can be told to quit even while its window would rather hide."""

    quit_requested = Signal()

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Quit:  # Such as Cmd+Q
            self.quit_requested.emit()
        return super().event(event)


class SingleInstance(QObject):
    """Makes opening the app a second time show the window that's already there.

    Two copies syncing at once would overwrite each other's records.
    """

    opened_again = Signal()

    def __init__(self, parent: QObject):
        super().__init__(parent)
        # Each user's data folder is different, so this keeps users separate too
        folder = str(data_root().resolve()).encode("utf-8")
        self._name = f"goodreads2storygraph-{hashlib.sha256(folder).hexdigest()[:16]}"
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._on_connection)

    def claim(self) -> bool:
        """Return True if this is the only copy running, or wake up the other one."""
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if socket.waitForConnected(500):
            socket.disconnectFromServer()
            return False
        QLocalServer.removeServer(self._name)  # Left behind after a crash
        self._server.listen(self._name)
        return True

    def _on_connection(self) -> None:
        self._server.nextPendingConnection().deleteLater()
        self.opened_again.emit()


class Controller(QObject):
    """Ties the window, tray icon and application together."""

    def __init__(self, app: App, settings: Settings):
        super().__init__(app)
        self._app = app
        icon = QIcon(str(ICON))
        app.setWindowIcon(icon)

        has_tray = QSystemTrayIcon.isSystemTrayAvailable()
        self.window = MainWindow(settings, can_hide=has_tray)
        self.window.closed_for_good.connect(self.quit)
        self.window.quit_for_update.connect(self.quit)
        app.quit_requested.connect(self._allow_quit)
        app.aboutToQuit.connect(self._stop_worker)

        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip(APP_NAME)
        self._menu = QMenu()
        self._add_menu_item("Open", self.show_window)
        self._add_menu_item("Quit", self.quit)
        self._tray.setContextMenu(self._menu)
        self._tray.messageClicked.connect(self.show_window)
        self.window.notify.connect(self._tray.showMessage)
        if sys.platform == "darwin":
            # Clicking the Dock icon
            app.applicationStateChanged.connect(self._on_state_changed)
        else:
            self._tray.activated.connect(self._on_tray_clicked)
        self._tray.show()

    def _add_menu_item(self, text: str, action) -> None:
        item = QAction(text, self._menu)
        item.triggered.connect(action)
        self._menu.addAction(item)

    def show_window(self) -> None:
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def quit(self) -> None:
        self._allow_quit()
        self._app.quit()

    def _allow_quit(self) -> None:
        self.window.quitting = True

    def _stop_worker(self) -> None:
        self.window.hide()
        self._tray.hide()
        self.window.worker.stop()
        self.window.worker.wait(20)

    def _on_tray_clicked(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_window()

    def _on_state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive and self.window.isHidden():
            self.show_window()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog=APP_NAME)
    parser.add_argument("--background", action="store_true", help="start without showing the window")
    # Used by the update script that desktop/updater.py runs on a Mac
    parser.add_argument("--update-failed", action="store_true", help=argparse.SUPPRESS)
    # Used by packaging/windows/installer.iss when uninstalling
    parser.add_argument("--forget-logins", action="store_true", help=argparse.SUPPRESS)
    # Used by .github/workflows/desktop.yml
    parser.add_argument("--self-test", metavar="REPORT", help=argparse.SUPPRESS)
    parser.add_argument("--install-update", metavar="INSTALLER", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    prepare_data_dir()
    if getattr(sys, "frozen", False):
        use_private_browser_folder()
        passwords.use_system_store()
    if args.self_test:
        return self_test(Path(args.self_test))
    if args.forget_logins:
        settings = Settings.load()
        for account in settings.accounts:
            forget_logins(account)
        settings.save()
        return 0
    if args.install_update:
        setup_logging()
        updater.install(Path(args.install_update))
        return 0

    app = App(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setQuitOnLastWindowClosed(False)

    instance = SingleInstance(app)
    if not instance.claim():
        return 0

    setup_logging()
    remove_old_files()
    settings = Settings.load()
    controller = Controller(app, settings)
    instance.opened_again.connect(controller.show_window)

    if settings.auto_sync:
        try:
            set_autostart(True)  # The app may have been moved since last time
        except Exception as e:
            logger.warning(f"Could not set up opening at login: {e}")
    controller.window.do_scheduled_work()
    if not args.background:
        controller.show_window()
    if args.update_failed:
        controller.window.show_update_was_blocked()
    return app.exec()


def self_test(report: Path) -> int:
    """Check that a packaged copy of the app works, for the build to run.

    Opens the window, saves a password, and opens a web page in both an installed
    browser and a downloaded one. The app has no console, so the outcome goes in a
    file, with a picture of the window next to it.
    """
    from playwright.sync_api import sync_playwright

    from .browsers import INSTALLED_BROWSERS, open_browser

    setup_logging()
    lines = [f"{APP_NAME} {__version__}"]
    try:
        app = App(sys.argv[:1])
        example = Account("example", "Example", saved_passwords=["goodreads", "storygraph"])
        controller = Controller(app, Settings(accounts=[example]))
        controller.show_window()
        app.processEvents()
        controller.window.grab().save(str(report.with_suffix(".png")))
        if app.windowIcon().availableSizes() == []:
            raise RuntimeError("The icon is missing")
        lines.append("window: ok")

        passwords.save("self-test", "goodreads", "pässword")
        if passwords.load("self-test", "goodreads") != "pässword":
            raise RuntimeError("The password didn't come back")
        passwords.delete("self-test", "goodreads")
        if passwords.load("self-test", "goodreads"):
            raise RuntimeError("The password wasn't deleted")
        lines.append("passwords: ok")

        try:
            updater.find_update()
        except requests.HTTPError:
            pass  # GitHub limits how often build machines can ask, but we did reach it
        lines.append("update check: ok")

        for name, installed in (("installed browser", INSTALLED_BROWSERS), ("downloaded browser", ())):
            with sync_playwright() as playwright:
                browser = open_browser(playwright, headless=False, installed=installed)
                page = browser.new_page()
                page.goto("data:text/html,<title>It works</title>")
                if page.title() != "It works":
                    raise RuntimeError(f"Unexpected page title: {page.title()!r}")
                lines.append(f"{name}: ok ({browser.version})")
        lines.append("PASSED")
        return 0
    except Exception:
        lines.append(traceback.format_exc())
        lines.append("FAILED")
        return 1
    finally:
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
