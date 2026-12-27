"""Tests for the desktop app, using the real window and a real browser on fake sites."""

import os
import plistlib
import sys
import time
from threading import Event

import pytest

pytest.importorskip("PySide6", reason="needs requirements-desktop.txt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from playwright.sync_api import Page
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from desktop import autostart, browsers, service, storage, window
from desktop.service import GOODREADS, STORYGRAPH, FirstSync, SyncRequest, explain
from desktop.storage import DAY, Settings
from sync import browser as sync_browser
from sync.config import Config
from sync.engine import SyncResult
from sync.exceptions import GoodreadsExportError, LoginRequiredError, StoryGraphUploadError, SyncError
from sync.selectors import StoryGraphSelectors

from .fake_sites import FakeSites, book, goodreads_csv

LIBRARY = [
    book("1", "Dune (Dune, #1)", **{"Date Read": "2024/03/09", "My Rating": "5", "My Review": "Très bien – 五"}),
    book("2", "Emma", shelf="to-read"),
    book("3", "Ulysses", shelf="currently-reading"),
]


@pytest.fixture(autouse=True)
def data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_PATH", str(tmp_path / "data"))
    return storage.prepare_data_dir()


@pytest.fixture
def sites(monkeypatch):
    """Send every browser the app opens to fake versions of the sites."""
    fake = FakeSites(list(LIBRARY))

    def open_fake_browser(playwright, headless, on_download=None):
        fake.browsers_opened_hidden.append(headless)
        # Really hidden, so the tests don't need a screen
        browser = browsers.open_browser(playwright, headless=True)
        new_context = browser.new_context
        browser.new_context = lambda **options: fake.serve(new_context(**options))
        return browser

    monkeypatch.setattr(service, "open_browser", open_fake_browser)
    # Nothing may reach the real sites, not even a request for their icon
    monkeypatch.setattr(sync_browser, "STEALTH_ARGS", [
        *sync_browser.STEALTH_ARGS, "--host-resolver-rules=MAP * ~NOTFOUND",
    ])
    # The real value never matches, which costs 10 seconds before a fallback check
    monkeypatch.setattr(StoryGraphSelectors, "LOGGED_IN_INDICATOR", 'a[href="/users/sign_out"]')
    # Pages served from memory don't need the pauses that real sites do
    pause = Page.wait_for_timeout
    monkeypatch.setattr(Page, "wait_for_timeout", lambda page, ms: pause(page, min(ms, 50)))
    monkeypatch.setattr(service, "Config", lambda accounts: Config(accounts, sync_delay_min=0, sync_delay_max=0))
    return fake


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def main_window(app):
    win = window.MainWindow(Settings.load(), can_hide=True)
    win.show()
    yield win
    win.worker.stop()
    win.worker.wait(30)
    win.quitting = True
    win.close()


def wait_until(condition, seconds=90):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "Timed out"
        QApplication.processEvents()
        time.sleep(0.01)


def sign_in_to_both(win):
    for site in (GOODREADS, STORYGRAPH):
        win.rows[site.key].button.click()
        wait_until(lambda: win._signing_in is None)


def answer_first_sync(monkeypatch, choice, storygraph_csv=None):
    def answer(dialog):
        dialog._options[choice].setChecked(True)
        if storygraph_csv:
            dialog.storygraph_csv = storygraph_csv
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(window.FirstSyncDialog, "exec", answer)


def do_sync(**request):
    return service.run_sync(
        SyncRequest(**request), on_stage=lambda s: None, on_progress=lambda *a: None, should_stop=lambda: False
    )


@pytest.mark.integration
class TestWholeApp:
    def test_sign_in_and_first_sync(self, main_window, sites, monkeypatch):
        sites.missing_from_storygraph = {"3"}
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        assert not main_window.sync_button.isEnabled()

        sign_in_to_both(main_window)
        assert main_window.rows["goodreads"].status.text() == "✓ Signed in"
        assert main_window.sync_button.isEnabled()

        main_window.sync_button.click()
        assert main_window.stop_button.isVisible()
        wait_until(lambda: not main_window.worker.busy and main_window.sync_button.isEnabled())

        assert main_window.message.text() == "2 books copied to StoryGraph. 1 book couldn't be copied."
        assert main_window.failed_button.isVisible()
        assert {"book": "uuid-1", "shelf": "read"} in sites.actions
        assert {"book": "uuid-1", "finished": "2024-3-9"} in sites.actions
        assert {"book": "uuid-1", "stars": "5", "review": "Très bien – 五"} in sites.actions
        assert {"book": "uuid-2", "shelf": "to read"} in sites.actions

        # Goodreads turns away hidden browsers
        assert sites.browsers_opened_hidden == [False, False, False]

        # The next sync has nothing to do except retry the one that failed
        sites.actions.clear()
        sites.missing_from_storygraph = set()
        main_window.sync_button.click()
        wait_until(lambda: main_window.sync_button.isEnabled())
        assert main_window.message.text() == "1 book copied to StoryGraph."
        assert sites.actions == [{"book": "uuid-3", "shelf": "currently reading"}]

    def test_expired_session_asks_user_to_sign_in_again(self, main_window, sites, monkeypatch):
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        sign_in_to_both(main_window)
        sites.signed_out = {"goodreads"}
        main_window.sync_button.click()
        wait_until(lambda: not main_window.stop_button.isVisible())

        assert "Goodreads has signed you out" in main_window.message.text()
        assert main_window.rows["goodreads"].status.text() == "Signed out"
        assert not main_window.sync_button.isEnabled()

        sites.signed_out = set()
        main_window.rows["goodreads"].button.click()
        wait_until(lambda: main_window._signing_in is None)
        assert main_window.sync_button.isEnabled()

    def test_cancel_signing_in(self, main_window, sites):
        sites.sign_in_automatically = False
        row = main_window.rows["goodreads"]
        row.button.click()
        assert row.button.text() == "Cancel"
        row.button.click()
        wait_until(lambda: main_window._signing_in is None)
        assert row.status.text() == "Not signed in"

    def test_user_can_say_they_have_signed_in(self, main_window, sites):
        """A way forward if a site changes so that we can't recognise being signed in."""
        sites.sign_in_automatically = False
        row = main_window.rows["storygraph"]
        row.button.click()
        assert row.confirm.isVisible()
        row.confirm.click()
        wait_until(lambda: main_window._signing_in is None)
        assert row.status.text() == "✓ Signed in"

    def test_offline(self, main_window, sites, monkeypatch):
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        sign_in_to_both(main_window)
        sites.offline = True
        main_window.sync_button.click()
        wait_until(lambda: main_window.sync_button.isEnabled())
        assert "Check your internet connection" in main_window.message.text()

    def test_rating_without_a_review_is_saved(self, sites):
        sites.books = [book("7", "Middlemarch", **{"My Rating": "4"})]
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(site, Event(), Event(), on_download=lambda: None)
        do_sync(first_sync=FirstSync.COPY_ALL)
        assert {"book": "uuid-7", "shelf": "read"} in sites.actions
        assert [a["stars"] for a in sites.actions if "stars" in a] == ["4"]

    @pytest.mark.parametrize("site_name", ["www.goodreads.com", "app.thestorygraph.com"])
    def test_closing_the_browser_window_is_not_mistaken_for_being_signed_out(self, sites, site_name):
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(site, Event(), Event(), on_download=lambda: None)
        sites.close_window_on = site_name
        with pytest.raises(SyncError) as error:
            do_sync(first_sync=FirstSync.COPY_ALL)
        assert "window was closed" in explain(error.value)

    def test_only_new_changes(self, sites):
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(site, Event(), Event(), on_download=lambda: None)
        assert do_sync(first_sync=FirstSync.ONLY_NEW) == SyncResult()
        assert sites.actions == []
        sites.books[1] = book("2", "Emma", shelf="read")
        assert do_sync().synced == 1
        assert sites.actions == [{"book": "uuid-2", "shelf": "read"}]

    def test_from_files(self, sites, tmp_path):
        assert service.sign_in(STORYGRAPH, Event(), Event(), on_download=lambda: None)
        goodreads, storygraph = tmp_path / "goodreads.csv", tmp_path / "storygraph.csv"
        goodreads.write_text(goodreads_csv(LIBRARY), encoding="utf-8")
        storygraph.write_text("Title,Authors,ISBN/UID\nDune,A. Writer,\n", encoding="utf-8")
        result = do_sync(
            goodreads_csv=str(goodreads), first_sync=FirstSync.COMPARE, storygraph_csv=str(storygraph)
        )
        assert result.synced == 2
        assert {a["book"] for a in sites.actions} == {"uuid-2", "uuid-3"}


class TestWindow:
    def test_closing_hides_when_syncing_daily_and_quits_otherwise(self, main_window):
        closed, notices = [], []
        main_window.closed_for_good.connect(lambda: closed.append(True))
        main_window.notify.connect(lambda title, text: notices.append(title))
        main_window.auto_sync.setChecked(True)
        assert Settings.load().auto_sync
        main_window.close()
        assert main_window.isHidden() and not closed and notices == ["Still running"]

        main_window.show()
        main_window.auto_sync.setChecked(False)
        main_window.close()
        assert closed

    def test_start_over_forgets_everything(self, main_window, monkeypatch):
        files = [GOODREADS.session_file, STORYGRAPH.session_file, service.history_file()]
        for path in files:
            path.write_text("{}")
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Ok)
        main_window.start_over_action.trigger()
        assert not any(path.exists() for path in files)

    def test_first_sync_needs_a_file_to_compare(self, main_window):
        dialog = window.FirstSyncDialog(main_window)
        assert not dialog._start.isEnabled()
        dialog._options[FirstSync.COPY_ALL].setChecked(True)
        assert dialog._start.isEnabled()
        dialog._options[FirstSync.COMPARE].setChecked(True)
        assert not dialog._start.isEnabled()

    @pytest.mark.parametrize("result,expected", [
        (SyncResult(), "StoryGraph is already up to date."),
        (SyncResult(stopped=True), "Stopped."),
        (SyncResult(synced=1), "1 book copied to StoryGraph."),
        (SyncResult(synced=5, stopped=True), "5 books copied to StoryGraph. Click Sync Now to carry on with the rest."),
    ])
    def test_describe_result(self, result, expected):
        assert window.describe_result(result) == expected


class TestStorage:
    def test_settings_survive_restart_and_damage(self, data_dir):
        Settings(auto_sync=True, last_success=5, signed_out=["goodreads"]).save()
        assert Settings.load() == Settings(auto_sync=True, last_success=5, signed_out=["goodreads"])
        (data_dir / "settings.json").write_text("{oops")
        assert Settings.load() == Settings()

    @pytest.mark.parametrize("settings,due", [
        (Settings(auto_sync=False), False),
        (Settings(auto_sync=True, last_success=100 * DAY - DAY, last_attempt=100 * DAY - DAY), True),
        (Settings(auto_sync=True, last_success=100 * DAY - 60, last_attempt=100 * DAY - 60), False),
        (Settings(auto_sync=True, last_success=90 * DAY, last_attempt=100 * DAY - 60), False),
    ])
    def test_is_sync_due(self, settings, due):
        assert settings.is_sync_due(100 * DAY) is due

    def test_old_files_are_removed(self, data_dir):
        old, new = data_dir / "artifacts" / "old.csv", data_dir / "artifacts" / "new.csv"
        old.parent.mkdir()
        old.touch()
        new.touch()
        os.utime(old, (0, 0))
        storage.remove_old_files()
        assert not old.exists() and new.exists()

    @pytest.mark.skipif(os.name != "posix", reason="Windows keeps this folder private already")
    def test_data_folder_is_private(self, data_dir):
        assert data_dir.stat().st_mode & 0o077 == 0


class TestExplain:
    @pytest.mark.parametrize("error,expected", [
        (LoginRequiredError("StoryGraph"), "StoryGraph has signed you out"),
        (GoodreadsExportError("Login failed: net::ERR_NAME_NOT_RESOLVED"), "internet connection"),
        (GoodreadsExportError("Export generation timed out after 300s"), "about 10 minutes"),
        (GoodreadsExportError("Export failed: no button"), "Goodreads Export File"),
        (StoryGraphUploadError("StoryGraph stopped responding"), "saved"),
        (browsers.NoBrowserError("Downloading a browser failed"), "Google Chrome"),
        (StoryGraphUploadError("Page.goto: Target page, context or browser has been closed"), "window was closed"),
        (ValueError("huh"), "Something went wrong"),
    ])
    def test_messages(self, error, expected):
        assert expected in explain(error)

    def test_wrong_file(self, tmp_path):
        path = tmp_path / "photo.csv"
        path.write_bytes(b"\xff\xd8\xff not a csv")
        with pytest.raises(service.BadFileError, match="doesn't look like a Goodreads export"):
            do_sync(goodreads_csv=str(path))


class TestAutostart:
    def test_mac(self, monkeypatch, tmp_path):
        monkeypatch.setattr(autostart.Path, "home", lambda: tmp_path)
        autostart._set_mac(True, "/Applications/App.app/Contents/MacOS/App")
        agent = tmp_path / "Library" / "LaunchAgents" / f"{autostart.APP_ID}.plist"
        settings = plistlib.loads(agent.read_bytes())
        assert settings["ProgramArguments"] == ["/Applications/App.app/Contents/MacOS/App", "--background"]
        autostart._set_mac(False, "")
        assert not agent.exists()

    @pytest.mark.skipif(sys.platform != "win32", reason="uses the Windows registry")
    def test_windows(self, monkeypatch):
        import winreg
        monkeypatch.setattr(autostart, "RUN_VALUE", "GoodreadsToStoryGraphTest")
        autostart._set_windows(True, r"C:\Apps\App.exe")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY) as key:
            assert winreg.QueryValueEx(key, autostart.RUN_VALUE)[0] == r'"C:\Apps\App.exe" --background'
            autostart._set_windows(False, "")
            autostart._set_windows(False, "")  # Already off
            with pytest.raises(FileNotFoundError):
                winreg.QueryValueEx(key, autostart.RUN_VALUE)
