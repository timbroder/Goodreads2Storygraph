"""Tests for the desktop app, using the real window and a real browser on fake sites."""

import json
import os
import plistlib
import sys
import time
from threading import Event

import pytest

keyring = pytest.importorskip("keyring", reason="needs requirements-desktop.txt")
pytest.importorskip("PySide6", reason="needs requirements-desktop.txt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from keyring.backend import KeyringBackend
from keyring.errors import KeyringError, PasswordDeleteError
from playwright.sync_api import Page
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from desktop import autostart, browsers, dialogs, passwords, service, storage, updater, window
from desktop.service import GOODREADS, STORYGRAPH, FirstSync, SyncRequest, explain
from desktop.storage import DAY, Account, Settings
from sync import browser as sync_browser, storygraph
from sync.config import Config
from sync.engine import SyncResult
from sync.exceptions import GoodreadsExportError, LoginRequiredError, StoryGraphUploadError, SyncError
from sync.selectors import StoryGraphSelectors
from sync.state import load_state, mark_book_synced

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


@pytest.fixture(autouse=True)
def password_store():
    """Keep test passwords out of the real Keychain or Credential Manager."""

    class MemoryKeyring(KeyringBackend):
        priority = 1

        def __init__(self):
            super().__init__()
            self.passwords = {}

        def set_password(self, service, username, password):
            self.passwords[username] = password

        def get_password(self, service, username):
            return self.passwords.get(username)

        def delete_password(self, service, username):
            if self.passwords.pop(username, None) is None:
                raise PasswordDeleteError()

    store = MemoryKeyring()
    keyring.set_keyring(store)
    return store.passwords


@pytest.fixture
def account():
    return Account(id="a1", name="Tim")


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
    # They have no requests to wait for after loading, and "networkidle" takes half a second to say so
    wait = Page.wait_for_load_state
    monkeypatch.setattr(Page, "wait_for_load_state", lambda page, state=None, **options: wait(page, "load", **options))
    monkeypatch.setattr(
        service, "Config", lambda accounts, **options: Config(accounts, sync_delay_min=0, sync_delay_max=0, **options)
    )
    return fake


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def main_window(app, account):
    """The window, with one account that hasn't signed in anywhere."""
    settings = Settings(accounts=[account])
    settings.save()
    win = window.MainWindow(settings, can_hide=True)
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


def wait_for_job(worker):
    """Wait for a background job, and for the window to deal with everything it reported."""
    wait_until(lambda: not worker.busy)
    QApplication.processEvents()  # The job's signals were all queued before it ended


def row_for(win, site, account_id="a1"):
    return win.cards[account_id].rows[site.key]


def sign_in_to_both(win):
    for site in (GOODREADS, STORYGRAPH):
        row_for(win, site).button.click()
        wait_until(lambda: win._signing_in is None)


def sync_and_wait(win):
    win.sync_button.click()
    wait_for_job(win.worker)


def fill_in_account(monkeypatch, name, **logins):
    """Answer the next account dialog. Logins are (email, password) by site key."""
    def answer(dialog):
        dialog.name.setText(name)
        for key, (email, password) in logins.items():
            dialog.logins[key].email.setText(email)
            dialog.logins[key].password.setText(password)
        assert dialog.save_button.isEnabled()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(window.AccountDialog, "exec", answer)


def answer_first_sync(monkeypatch, choice, storygraph_csv=None):
    def answer(dialog):
        dialog._options[choice].setChecked(True)
        if storygraph_csv:
            dialog.storygraph_csv = storygraph_csv
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(window.FirstSyncDialog, "exec", answer)


def do_sync(account, **request):
    return service.run_sync(
        SyncRequest(account, **request), on_stage=lambda s: None, on_progress=lambda *a: None, should_stop=lambda: False
    )


@pytest.mark.integration
class TestWholeApp:
    def test_sign_in_and_first_sync(self, main_window, sites, monkeypatch):
        sites.missing_from_storygraph = {"3"}
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        assert not main_window.sync_button.isEnabled()

        sign_in_to_both(main_window)
        assert row_for(main_window, GOODREADS).status.text() == "✓ Signed in"
        assert main_window.sync_button.isEnabled()

        main_window.sync_button.click()
        assert main_window.stop_button.isVisible()
        wait_until(lambda: not main_window.worker.busy and main_window.sync_button.isEnabled())

        assert main_window.message.text() == "2 books copied to StoryGraph. 1 book couldn't be copied."
        assert main_window.failed_button.isVisible()
        assert {"book": "uuid-1", "shelf": "read"} in sites.actions
        assert sites.reads["uuid-1"] == ["2024/03/09"]  # Not today
        assert {"book": "uuid-1", "stars": "5", "review": "Très bien – 五"} in sites.actions
        assert {"book": "uuid-2", "shelf": "to read"} in sites.actions

        # Goodreads turns away hidden browsers
        assert sites.browsers_opened_hidden == [False, False, False]

        # The next sync has nothing to do except retry the one that failed
        sites.actions.clear()
        sites.missing_from_storygraph = set()
        sync_and_wait(main_window)
        assert main_window.message.text() == "1 book copied to StoryGraph."
        assert sites.actions == [{"book": "uuid-3", "shelf": "currently reading"}]

    def test_test_mode_stops_early_and_the_rest_can_follow(self, main_window, sites, monkeypatch):
        monkeypatch.setattr(window, "TEST_BOOKS", 2)
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        sign_in_to_both(main_window)
        main_window.test_mode.trigger()
        assert main_window.sync_button.text() == "Sync 2 Books"
        assert main_window.message.text().startswith("Test mode: syncing will stop after 2 books")
        sync_and_wait(main_window)
        assert main_window.message.text() == (
            "2 books copied to StoryGraph. To copy the rest, untick Test Mode in the File menu, then click Sync Now."
        )
        assert len(sites.shelves) == 2

        main_window.test_mode.trigger()
        assert main_window.sync_button.text() == "Sync Now"
        sync_and_wait(main_window)
        assert main_window.message.text() == "1 book copied to StoryGraph."
        assert len(sites.shelves) == 3

    def test_expired_session_asks_user_to_sign_in_again(self, main_window, sites, monkeypatch):
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        sign_in_to_both(main_window)
        sites.signed_out = {"goodreads"}
        sync_and_wait(main_window)

        assert "Goodreads has signed you out" in main_window.message.text()
        assert row_for(main_window, GOODREADS).status.text() == "Needs you to sign in"
        assert not main_window.sync_button.isEnabled()

        sites.signed_out = set()
        row_for(main_window, GOODREADS).button.click()
        wait_until(lambda: main_window._signing_in is None)
        assert main_window.sync_button.isEnabled()

    def test_cancel_signing_in(self, main_window, sites):
        sites.sign_in_automatically = False
        row = row_for(main_window, GOODREADS)
        row.button.click()
        assert row.button.text() == "Cancel"
        row.button.click()
        wait_until(lambda: main_window._signing_in is None)
        assert row.status.text() == "Not signed in"

    def test_user_can_say_they_have_signed_in(self, main_window, sites):
        """A way forward if a site changes so that we can't recognise being signed in."""
        sites.sign_in_automatically = False
        row = row_for(main_window, STORYGRAPH)
        row.button.click()
        assert row.confirm.isVisible()
        row.confirm.click()
        wait_until(lambda: main_window._signing_in is None)
        assert row.status.text() == "✓ Signed in"

    def test_accounts_with_passwords_are_kept_apart(self, main_window, sites, monkeypatch):
        sites.password = "hunter2"
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        main_window.settings.accounts.clear()
        for name in ("Ana", "Ben"):
            login = (f"{name.lower()}@example.com", "hunter2")
            fill_in_account(monkeypatch, name, goodreads=login, storygraph=login)
            main_window.add_button.click()
        ana, ben = Settings.load().accounts
        assert row_for(main_window, GOODREADS, ana.id).status.text() == "✓ Password saved"
        assert "hunter2" not in (storage.data_root() / "settings.json").read_text()

        sync_and_wait(main_window)
        assert main_window.message.text() == (
            "Ana: 3 books copied to StoryGraph.\nBen: 3 books copied to StoryGraph."
        )
        half = len(sites.used_by) // 2
        assert half and sites.used_by == ["ana@example.com"] * half + ["ben@example.com"] * half
        assert row_for(main_window, STORYGRAPH, ben.id).status.text() == "✓ Signed in"

    def test_changed_password(self, main_window, sites, monkeypatch):
        sites.password = "new"
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        fill_in_account(
            monkeypatch, "Tim", goodreads=("t@example.com", "old"), storygraph=("t@example.com", "new")
        )
        main_window.cards["a1"].edit.click()
        sync_and_wait(main_window)
        assert main_window.message.text().startswith(
            "Couldn't sign in to Goodreads with the saved password."
        )
        assert row_for(main_window, GOODREADS).status.text() == "Needs you to sign in"
        assert not main_window.sync_button.isEnabled()

        fill_in_account(monkeypatch, "Tim", goodreads=("t@example.com", "new"))
        main_window.cards["a1"].edit.click()
        sync_and_wait(main_window)
        assert main_window.message.text() == "3 books copied to StoryGraph."

    def test_offline(self, main_window, sites, monkeypatch):
        answer_first_sync(monkeypatch, FirstSync.COPY_ALL)
        sign_in_to_both(main_window)
        sites.offline = True
        sync_and_wait(main_window)
        assert "Check your internet connection" in main_window.message.text()

    def test_rating_without_a_review_is_saved(self, account, sites):
        sites.books = [book("7", "Middlemarch", **{"My Rating": "4"})]
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(account, site, Event(), Event(), on_download=lambda: None)
        do_sync(account, first_sync=FirstSync.COPY_ALL)
        assert {"book": "uuid-7", "shelf": "read"} in sites.actions
        assert [a["stars"] for a in sites.actions if "stars" in a] == ["4"]

    @pytest.mark.parametrize("site_name", ["www.goodreads.com", "app.thestorygraph.com"])
    def test_closing_the_browser_window_is_not_mistaken_for_being_signed_out(self, account, sites, site_name):
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(account, site, Event(), Event(), on_download=lambda: None)
        sites.close_window_on = site_name
        with pytest.raises(SyncError) as error:
            do_sync(account, first_sync=FirstSync.COPY_ALL)
        assert "window was closed" in explain(error.value)

    def test_only_new_changes(self, account, sites):
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(account, site, Event(), Event(), on_download=lambda: None)
        assert do_sync(account, first_sync=FirstSync.ONLY_NEW) == SyncResult()
        assert sites.actions == []
        sites.books[1] = book("2", "Emma", shelf="read")
        assert do_sync(account).synced == 1
        assert sites.shelves == {"uuid-2": "read"}

    def test_from_files(self, account, sites, tmp_path):
        assert service.sign_in(account, STORYGRAPH, Event(), Event(), on_download=lambda: None)
        goodreads, storygraph = tmp_path / "goodreads.csv", tmp_path / "storygraph.csv"
        goodreads.write_text(goodreads_csv(LIBRARY), encoding="utf-8")
        storygraph.write_text("Title,Authors,ISBN/UID\nDune,A. Writer,\n", encoding="utf-8")
        result = do_sync(
            account, goodreads_csv=str(goodreads), first_sync=FirstSync.COMPARE, storygraph_csv=str(storygraph)
        )
        assert result.synced == 2
        assert {a["book"] for a in sites.actions} == {"uuid-2", "uuid-3"}

    @pytest.fixture
    def signed_in(self, account, sites):
        for site in (GOODREADS, STORYGRAPH):
            assert service.sign_in(account, site, Event(), Event(), on_download=lambda: None)
        return account

    @pytest.mark.parametrize("button_text", [str.lower, str.capitalize])
    def test_moves_books_already_on_storygraph(self, signed_in, sites, button_text):
        sites.button_text = button_text
        sites.shelves.update({"uuid-1": "currently reading", "uuid-3": "to read"})
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert sites.shelves == {"uuid-1": "read", "uuid-2": "to read", "uuid-3": "currently reading"}

    @pytest.mark.parametrize("shelf_forms, succeeds", [(True, True), (False, False)])
    def test_rereading(self, signed_in, sites, shelf_forms, succeeds):
        """StoryGraph has another name for this, so only the form shows which shelf it is."""
        sites.shelf_forms = shelf_forms
        sites.books = [book("1", "Dune")]
        do_sync(signed_in, first_sync=FirstSync.COPY_ALL)
        sites.books = [book("1", "Dune", shelf="currently-reading")]
        assert len(do_sync(signed_in).failed) == (not succeeds)
        assert sites.shelves["uuid-1"] == ("currently reading" if succeeds else "read")

    @pytest.mark.parametrize("goodreads, storygraph", [
        ("to-read", "read"), ("to-read", "currently reading"), ("currently-reading", "read"),
        ("read", "did not finish"), ("read", "paused"),
    ])
    def test_books_further_along_on_storygraph_are_left_there(self, signed_in, sites, goodreads, storygraph):
        sites.books = [book("1", "Dune", shelf=goodreads, **{"Date Read": "2024/03/09"})]
        sites.shelves["uuid-1"] = storygraph
        sites.add_read("uuid-1", finish="2020/05/05")
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert (sites.shelves, sites.reads) == ({"uuid-1": storygraph}, {"uuid-1": ["2020/05/05"]})

    def test_books_go_back_if_that_was_done_on_goodreads(self, signed_in, sites):
        sites.books = [book("1", "Dune")]
        do_sync(signed_in, first_sync=FirstSync.COPY_ALL)
        sites.books = [book("1", "Dune", shelf="to-read")]
        do_sync(signed_in)
        assert sites.shelves == {"uuid-1": "to read"}

    def test_shelves_without_forms(self, signed_in, sites):
        sites.shelf_forms = False
        sites.shelves["uuid-3"] = "to read"
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert sites.shelves == {"uuid-1": "read", "uuid-2": "to read", "uuid-3": "currently reading"}

    def test_finds_books_by_title_without_mixing_up_a_series(self, signed_in, sites):
        sites.books = [
            book("1", "Julie of the Wolves (Julie of the Wolves, #1)", ISBN13=""),
            book("2", "Julie (Julie of the Wolves, #2)", shelf="currently-reading", ISBN13=""),
        ]
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert sites.shelves == {"uuid-1": "read", "uuid-2": "currently reading"}

    def test_exact_title_is_chosen_over_a_similar_one(self, signed_in, sites):
        sites.books = [
            book("1", "The Macross Saga: Doomsday Two", ISBN13=""), book("2", "The Macross Saga: Doomsday", ISBN13=""),
        ]
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert sites.shelves == {"uuid-1": "read", "uuid-2": "read"}

    def test_other_books_by_the_author_are_not_used_instead(self, signed_in, sites):
        sites.books = [book("1", "Emma Two", ISBN13=""), book("2", "Emma", ISBN13="")]
        sites.missing_from_storygraph = {"2"}
        assert [b.title for b, _ in do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed] == ["Emma"]
        assert sites.shelves == {"uuid-1": "read"}

    @pytest.mark.parametrize("reads, shelf, expected", [
        ([], None, ["2024/03/09"]),
        ([("", "")], "read", ["2024/03/09"]),
        ([("", "2024/03/09")], "read", ["2024/03/09"]),
        ([("", "2024/03/09")], "to read", ["2024/03/09"]),  # Changing the shelf adds a read
        ([("2024/03/01", "")], "currently reading", ["2024/03/01-2024/03/09"]),
        ([("2025/01/01", "")], "currently reading", ["2024/03/09"]),  # Can't start after finishing
        ([("", "2020/05/05")], "read", ["2020/05/05"]),  # Not ours to change
    ])
    def test_dates_are_copied_without_adding_reads(self, signed_in, sites, reads, shelf, expected):
        sites.books = [book("1", "Dune", **{"Date Read": "2024/03/09"})]
        for start, finish in reads:
            sites.add_read("uuid-1", start, finish)
        if shelf:
            sites.shelves["uuid-1"] = shelf
        for force in (False, True):
            result = do_sync(signed_in, first_sync=None if force else FirstSync.COPY_ALL)
            assert result.failed == []
            assert sites.reads == {"uuid-1": expected}
            assert sites.shelves == {"uuid-1": "read"}
            assert load_state("a1")["books"]["1"]["date_read"] == "2024/03/09"
            state = load_state("a1")
            state["books"]["1"].update(row_hash="", date_read="")  # Send it all again
            storage_file = service.history_file(signed_in)
            storage_file.write_text(json.dumps(state))

    def test_book_without_a_date_is_not_given_todays(self, signed_in, sites):
        sites.books = [book("1", "Dune")]
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert sites.reads == {"uuid-1": [""]}

    def test_reading_a_book_again(self, signed_in, sites):
        sites.books = [book("1", "Dune", **{"Date Read": "2024/03/09", "Read Count": "1"})]
        do_sync(signed_in, first_sync=FirstSync.COPY_ALL)
        sites.books = [book("1", "Dune", **{"Date Read": "2026/04/05", "Read Count": "2"})]
        do_sync(signed_in)
        assert sites.reads == {"uuid-1": ["2024/03/09", "2026/04/05"]}
        sites.books = [book("1", "Dune", **{"Date Read": "2026/04/06", "Read Count": "2"})]  # Corrected
        do_sync(signed_in)
        assert sites.reads == {"uuid-1": ["2024/03/09", "2026/04/06"]}

    def test_date_that_cannot_be_saved_is_corrected_later(self, signed_in, sites, data_dir):
        sites.dates_work = False
        assert do_sync(signed_in, first_sync=FirstSync.COPY_ALL).failed == []
        assert load_state("a1")["books"]["1"]["date_read"] == ""
        assert list(data_dir.rglob("*date_not_set*"))  # A picture of the page, to see what was wrong

        sites.dates_work = True
        sites.books[0] = {**sites.books[0], "My Rating": "4"}
        do_sync(signed_in)
        assert sites.reads["uuid-1"] == ["2024/03/09"]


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

    def test_one_account_failing_does_not_stop_the_others(self, main_window, monkeypatch):
        def run_sync(request, **callbacks):
            if request.account.name == "Tim":
                raise service.PasswordRejectedError("StoryGraph")
            return SyncResult(synced=2)

        monkeypatch.setattr(service, "run_sync", run_sync)
        tim, ana = main_window.settings.accounts[0], main_window.settings.add_account("Ana")
        for ready in (tim, ana):
            ready.saved_passwords = ["goodreads", "storygraph"]
            service.history_file(ready).write_text("{}")
        main_window._rebuild_cards()
        sync_and_wait(main_window)
        first, second = main_window.message.text().split("\n")
        assert first.startswith("Tim: Couldn't sign in to StoryGraph")
        assert second == "Ana: 2 books copied to StoryGraph."
        assert tim.needs_sign_in == ["storygraph"] and not tim.last_success and ana.last_success

    def test_daily_sync_ignores_test_mode(self, main_window, monkeypatch):
        requests = []
        monkeypatch.setattr(main_window.worker, "sync", requests.extend)
        account = main_window.settings.accounts[0]
        account.saved_passwords = ["goodreads", "storygraph"]
        service.history_file(account).write_text("{}")
        main_window.test_mode.trigger()
        main_window._sync_clicked()
        main_window.settings.auto_sync = True
        main_window.do_scheduled_work()
        assert [request.max_books for request in requests] == [window.TEST_BOOKS, None]

    def test_daily_sync_covers_only_accounts_that_are_due(self, main_window, monkeypatch):
        synced = []
        monkeypatch.setattr(main_window.worker, "sync", synced.extend)
        for name in ("Due", "Just synced", "New", "Signed out"):
            added = main_window.settings.add_account(name)
            added.saved_passwords = ["goodreads", "storygraph"]
            if name != "New":
                service.history_file(added).write_text("{}")
        main_window.settings.accounts[2].last_success = time.time()
        main_window.settings.accounts[4].needs_sign_in = ["goodreads"]
        main_window._rebuild_cards()

        main_window.do_scheduled_work()
        assert synced == []
        main_window.auto_sync.setChecked(True)
        main_window.do_scheduled_work()
        assert [request.account.name for request in synced] == ["Due"]

    def test_comparing_again(self, main_window, account, monkeypatch):
        requests = []
        monkeypatch.setattr(main_window.worker, "sync", requests.extend)
        monkeypatch.setattr(window.service, "is_ready", lambda account: True)
        main_window._refresh()
        assert not main_window.compare_action.isEnabled()  # It asks during the first sync

        mark_book_synced(account.id, "1", "hash")
        main_window._refresh()
        monkeypatch.setattr(window, "choose_csv", lambda *args: "storygraph.csv")
        monkeypatch.setattr(QMessageBox, "information", lambda *args: QMessageBox.StandardButton.Cancel)
        main_window.compare_action.trigger()
        assert requests == []
        monkeypatch.setattr(QMessageBox, "information", lambda *args: QMessageBox.StandardButton.Ok)
        main_window.compare_action.trigger()
        assert [(r.account, r.first_sync, r.storygraph_csv) for r in requests] == [
            (account, FirstSync.COMPARE, "storygraph.csv")
        ]

    def test_first_sync_needs_a_file_to_compare(self, main_window, account):
        dialog = window.FirstSyncDialog(main_window, account)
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
    def test_describe_outcome(self, result, expected):
        assert window.describe_outcome(result) == expected


class TestAccounts:
    def test_dialog_needs_a_new_name_and_whole_logins(self, main_window):
        dialog = dialogs.AccountDialog(main_window, None, ["Tim"])
        goodreads = dialog.logins["goodreads"]
        assert not dialog.save_button.isEnabled()
        dialog.name.setText("tim")
        assert not dialog.save_button.isEnabled()  # Taken
        dialog.name.setText("Sam")
        assert dialog.save_button.isEnabled()  # Will sign in by hand
        goodreads.email.setText("sam@example.com")
        assert not dialog.save_button.isEnabled()
        goodreads.password.setText("x")
        assert dialog.save_button.isEnabled()

    def test_saved_password_is_kept_only_for_the_same_email(self, main_window, account):
        service.set_login(account, GOODREADS, "tim@example.com", "x")
        dialog = dialogs.AccountDialog(main_window, account, [])
        assert dialog.save_button.isEnabled()
        assert dialog.logins["goodreads"].values == ("tim@example.com", "")  # Never shown
        dialog.logins["goodreads"].email.setText("sam@example.com")
        assert not dialog.save_button.isEnabled()

    def test_changing_login(self, account, password_store):
        session = STORYGRAPH.session_file(account)
        service.set_login(account, STORYGRAPH, "old@example.com", "x")
        session.write_text("{}")
        service.history_file(account).write_text("{}")
        account.needs_sign_in = ["storygraph"]

        service.set_login(account, STORYGRAPH, "old@example.com", "")  # Nothing changed
        assert session.exists() and account.needs_sign_in and password_store == {"a1/storygraph": "x"}
        service.set_login(account, STORYGRAPH, "new@example.com", "y")  # Someone else's library
        assert not session.exists() and not service.history_file(account).exists()
        assert service.is_connected(account, STORYGRAPH)
        service.set_login(account, STORYGRAPH, "", "")
        assert password_store == {} and not service.is_connected(account, STORYGRAPH)

    def test_removing_an_account_forgets_everything(self, main_window, account, password_store, monkeypatch):
        service.set_login(account, GOODREADS, "tim@example.com", "x")
        files = [STORYGRAPH.session_file(account), service.history_file(account)]
        for path in files:
            path.write_text("{}")
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Ok)
        monkeypatch.setattr(window.AccountDialog, "exec", lambda dialog: dialog._remove() or 0)
        main_window.cards["a1"].edit.click()
        assert password_store == {} and not any(path.exists() for path in files)
        assert Settings.load().accounts == [] and main_window.cards == {}

    def test_password_store_not_working(self, main_window, monkeypatch):
        def refuse(*args):
            raise KeyringError("no")
        warnings = []
        monkeypatch.setattr(passwords, "save", refuse)
        monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[2]))
        fill_in_account(monkeypatch, "Sam", goodreads=("sam@example.com", "x"))
        main_window.add_button.click()
        assert "Couldn't save the password" in warnings[0]
        assert Settings.load().accounts[1].saved_passwords == []


class TestUpdating:
    UPDATE = updater.Update("9.9.9", "https://example.com/app", "abc")

    @pytest.fixture
    def informed(self, monkeypatch):
        """What the app has said in message boxes."""
        messages = []
        monkeypatch.setattr(QMessageBox, "information", lambda *a: messages.append(a[2]))
        return messages

    def check(self, win, monkeypatch, outcome):
        def find_update():
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(updater, "find_update", find_update)
        win.check_updates_action.trigger()
        wait_for_job(win.update_worker)

    def test_one_click_installs_and_closes(self, main_window, informed, monkeypatch, tmp_path):
        installed, closing = [], []
        monkeypatch.setattr(updater, "download", lambda update, on_progress: tmp_path / update.version)
        monkeypatch.setattr(updater, "install", installed.append)
        main_window.quit_for_update.connect(lambda: closing.append(True))
        assert main_window.banner.isHidden()
        self.check(main_window, monkeypatch, self.UPDATE)
        assert main_window.banner.text.text() == "Version 9.9.9 is ready to install."
        assert informed == []

        main_window.banner.button.click()
        assert not main_window.banner.button.isEnabled()
        wait_until(lambda: closing, 10)
        assert installed == [tmp_path / "9.9.9"]

    def test_failure_can_be_tried_again(self, main_window, monkeypatch):
        def fail(*args):
            raise updater.UpdateError("Move the app first.")

        monkeypatch.setattr(updater, "download", fail)
        self.check(main_window, monkeypatch, self.UPDATE)
        main_window.banner.button.click()
        wait_until(lambda: main_window.banner.button.text() == "Try Again", 10)
        assert main_window.banner.text.text() == "Move the app first."
        assert main_window.banner.button.isEnabled() and main_window.add_button.isEnabled()

    @pytest.mark.parametrize("outcome,expected", [
        (None, "You have the latest version"), (OSError("offline"), "Couldn't check for updates"),
    ])
    def test_nothing_to_install(self, main_window, informed, monkeypatch, outcome, expected):
        self.check(main_window, monkeypatch, outcome)
        assert informed[0].startswith(expected) and main_window.banner.isHidden()

    def test_hidden_app_notifies_once(self, main_window, monkeypatch):
        notices = []
        main_window.notify.connect(lambda title, text: notices.append(title))
        main_window.hide()
        self.check(main_window, monkeypatch, self.UPDATE)
        self.check(main_window, monkeypatch, self.UPDATE)
        assert notices == ["Update available"]


class TestStorage:
    def test_settings_survive_restart_and_damage(self, data_dir):
        settings = Settings(auto_sync=True, accounts=[Account("a1", "Tim", {"goodreads": "t@example.com"})])
        settings.save()
        assert Settings.load() == settings
        (data_dir / "settings.json").write_text("{oops")
        assert Settings.load() == Settings()

    @pytest.mark.parametrize("last_success,last_attempt,due", [
        (100 * DAY - DAY, 100 * DAY - DAY, True),
        (100 * DAY - 60, 100 * DAY - 60, False),
        (90 * DAY, 100 * DAY - 60, False),
    ])
    def test_is_sync_due(self, account, last_success, last_attempt, due):
        account.last_success, account.last_attempt = last_success, last_attempt
        assert account.is_sync_due(100 * DAY) is due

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

    def test_wrong_file(self, account, tmp_path):
        path = tmp_path / "photo.csv"
        path.write_bytes(b"\xff\xd8\xff not a csv")
        with pytest.raises(service.BadFileError, match="doesn't look like a Goodreads export"):
            do_sync(account, goodreads_csv=str(path))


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
