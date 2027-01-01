"""Tests for the sync loop shared by the command line and the desktop app."""

import json
import logging
from datetime import date

import pytest
from playwright.sync_api import Error as BrowserError

from sync import engine
from sync.config import AccountConfig, Config
from sync.exceptions import BookNotFoundError, BookSyncError, StoryGraphUploadError
from sync.main import seed_state
from sync.state import get_state_file, load_state, mark_book_synced

from .fake_sites import book, goodreads_csv


class FakeClient:
    """Stands in for StoryGraphClient. `outcomes` maps titles to exceptions to raise."""

    outcomes = {}
    added = []
    dates_added = []
    changed = []  # For each book, whether it was changed on Goodreads
    replacing = []  # For each book, what is known about the date it may have on StoryGraph
    can_add_dates = True

    def __init__(self, *args):
        pass

    def login(self):
        pass

    def add_book(self, record, send_date=True, copied_on=None, earlier_date="", is_changed=False):
        FakeClient.added.append(record.title)
        FakeClient.replacing.append((copied_on, earlier_date))
        FakeClient.changed.append(is_changed)
        if record.title in FakeClient.outcomes:
            raise FakeClient.outcomes[record.title]
        if send_date and record.date_read and FakeClient.can_add_dates:
            FakeClient.dates_added.append(record.date_read)
            return True
        return False

    def wait_with_jitter(self, *args):
        pass

    def close(self):
        pass


@pytest.fixture(autouse=True)
def fake_client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    monkeypatch.setattr(engine, "StoryGraphClient", FakeClient)
    FakeClient.outcomes, FakeClient.added = {}, []
    FakeClient.changed = []
    FakeClient.dates_added, FakeClient.replacing, FakeClient.can_add_dates = [], [], True


@pytest.fixture
def sync(tmp_path):
    def run(books, settings=None, **kwargs):
        path = tmp_path / "library.csv"
        path.write_text(goodreads_csv(books), encoding="utf-8")
        account = AccountConfig("default", "", "", "", "")
        FakeClient.added = []
        return engine.sync_csv(
            str(path), account, Config([account], **(settings or {})), logging.getLogger("test"),
            get_browser=lambda: None, **kwargs,
        )
    return run


BOOKS = [book("1", "One"), book("2", "Two"), book("3", "Three"), book("4", "Four")]


def test_syncs_everything_then_nothing(sync):
    assert sync(BOOKS).synced == 4
    assert sync(BOOKS).synced == 0
    assert FakeClient.added == []


def test_only_changed_books_are_synced_again(sync):
    sync(BOOKS)
    changed = [book("1", "One", **{"My Review": "Loved it"})] + BOOKS[1:]
    assert sync(changed).synced == 1
    assert FakeClient.added == ["One"]


def test_knows_which_books_were_changed_on_goodreads(sync):
    sync(BOOKS[:1])
    sync(BOOKS[:1], FORCE)
    sync([book("1", "One", shelf="to-read")])
    assert FakeClient.changed == [False, False, True]


def test_reports_progress_before_each_book(sync):
    seen = []
    sync(BOOKS[:2], on_progress=lambda i, total, b: seen.append((i, total, b.title)))
    assert seen == [(1, 2, "One"), (2, 2, "Two")]


def test_records_books_that_fail(sync):
    FakeClient.outcomes = {"Two": BookNotFoundError("no"), "Three": BookSyncError("bad page")}
    result = sync(BOOKS)
    assert result.synced == 2
    assert [(b.title, why) for b, why in result.failed] == [("Two", "not found"), ("Three", "bad page")]
    assert set(load_state("default")["failed_books"]) == {"2", "3"}


def test_stopping_keeps_progress_and_carries_on_next_time(sync):
    result = sync(BOOKS, should_stop=lambda: len(FakeClient.added) >= 2)
    assert (result.synced, result.stopped) == (2, True)
    result = sync(BOOKS)
    assert (result.synced, result.stopped) == (2, False)
    assert FakeClient.added == ["Three", "Four"]


def test_page_that_will_not_load_is_tried_again_without_counting_as_failed(sync):
    FakeClient.outcomes = {"Two": BrowserError("net::ERR_TIMED_OUT")}
    result = sync(BOOKS)
    assert (result.synced, result.skipped, result.failed) == (3, 1, [])
    assert load_state("default")["failed_books"] == {}
    FakeClient.outcomes = {}
    assert sync(BOOKS).synced == 1
    assert FakeClient.added == ["Two"]


def test_change_that_did_not_load_is_not_forgotten(sync):
    """The unchanged-CSV shortcut must not hide a changed book we never got to."""
    sync(BOOKS)
    changed = [book("1", "One", shelf="to-read")] + BOOKS[1:]
    FakeClient.outcomes = {"One": BrowserError("net::ERR_TIMED_OUT")}
    sync(changed)
    FakeClient.outcomes = {}
    assert sync(changed).synced == 1


def test_gives_up_when_the_connection_is_lost(sync):
    FakeClient.outcomes = {b["Title"]: BrowserError("net::ERR_INTERNET_DISCONNECTED") for b in BOOKS}
    with pytest.raises(StoryGraphUploadError, match="ERR_INTERNET_DISCONNECTED"):
        sync(BOOKS)
    assert len(FakeClient.added) == 3
    FakeClient.outcomes = {}
    assert sync(BOOKS).synced == 4


class TestSeedState:
    @pytest.fixture
    def goodreads(self, tmp_path):
        path = tmp_path / "goodreads.csv"
        path.write_text(goodreads_csv([
            book("1", "Dune (Dune, #1)"), book("2", "Emma"), book("3", "Persuasion"),
        ]), encoding="utf-8")
        return str(path)

    def test_compares_with_storygraph_export(self, goodreads, tmp_path):
        storygraph = tmp_path / "storygraph.csv"
        storygraph.write_text("Title,Authors,ISBN/UID\nDune,A. Writer,\nOther,B,9780000000002\n", encoding="utf-8")
        assert seed_state(goodreads, str(storygraph)) == 0
        assert set(load_state("default")["books"]) == {"1", "2"}  # By title, by ISBN

    @pytest.mark.parametrize("goodreads_shelf, storygraph_status, is_sent", [
        ("currently-reading", "to-read", True),
        ("read", "currently-reading", True),
        ("did-not-finish", "currently-reading", True),
        ("read", "read", False),
        ("currently-reading", "read", False),  # Finished on StoryGraph, so it's left alone
        ("to-read", "currently-reading", False),
        ("read", "did-not-finish", False),
        ("read", "paused", False),
        ("read", "", False),
    ])
    def test_sends_books_that_are_further_along_on_goodreads(
        self, tmp_path, goodreads_shelf, storygraph_status, is_sent
    ):
        goodreads, storygraph = tmp_path / "g.csv", tmp_path / "s.csv"
        goodreads.write_text(goodreads_csv([book("1", "Dune (Dune, #1)", shelf=goodreads_shelf)]), encoding="utf-8")
        storygraph.write_text(f"Title,ISBN/UID,Read Status\nDune,,{storygraph_status}\n", encoding="utf-8")
        assert seed_state(str(goodreads), str(storygraph)) == 0
        assert ("1" not in load_state("default")["books"]) == is_sent

    def test_comparing_again_remembers_which_dates_were_not_sent(self, goodreads, tmp_path):
        mark_book_synced("default", "1", "hash", date_read="")
        mark_book_synced("default", "2", "hash", date_read="2024/01/02")
        storygraph = tmp_path / "storygraph.csv"
        storygraph.write_text("Title,ISBN/UID,Read Status\nDune,,read\nEmma,,read\nPersuasion,,read\n", encoding="utf-8")
        assert seed_state(goodreads, str(storygraph)) == 0
        dates = {id: entry.get("date_read") for id, entry in load_state("default")["books"].items()}
        assert dates == {"1": "", "2": "2024/01/02", "3": None}

    def test_comparing_again_does_not_send_a_date_twice(self, sync, tmp_path):
        """A book we copied can have another title on StoryGraph, so it looks missing."""
        books = [book("1", "One", **{"Date Read": "2024/01/02"})]
        assert sync(books).synced == 1
        storygraph = tmp_path / "storygraph.csv"
        storygraph.write_text("Title,ISBN/UID,Read Status\nUno,,read\n", encoding="utf-8")
        assert seed_state(str(tmp_path / "library.csv"), str(storygraph)) == 0
        assert sync(books).synced == 1
        assert FakeClient.added == ["One"]  # The second time
        assert FakeClient.dates_added == ["2024/01/02"]

    @pytest.mark.parametrize("status, dates_read, is_sent", [
        ("read", "", True),
        ("read", "2026/12/29", True),
        ("read", "2026/12/29, 2024/01/02", False),
        ("read", "2023/12/30-2024/01/02", False),
        ("did-not-finish", "", False),  # Sending it would also change its shelf
    ])
    def test_comparing_sends_dates_that_could_not_be_copied(self, sync, tmp_path, status, dates_read, is_sent):
        books = [book("1", "One", **{"Date Read": "2024/01/02"})]
        FakeClient.can_add_dates = False
        sync(books)
        storygraph = tmp_path / "storygraph.csv"
        storygraph.write_text(f'Title,ISBN/UID,Read Status,Dates Read\nOne,,{status},"{dates_read}"\n', encoding="utf-8")
        assert seed_state(str(tmp_path / "library.csv"), str(storygraph)) == 0
        FakeClient.can_add_dates, FakeClient.replacing = True, []
        assert sync(books).synced == is_sent
        assert FakeClient.dates_added == (["2024/01/02"] if is_sent else [])
        if is_sent:  # StoryGraph may have used the day it was copied
            assert abs((FakeClient.replacing[0][0] - date.today()).days) <= 1
        assert sync(books).synced == 0

    def test_rejects_a_goodreads_export_given_as_the_storygraph_one(self, goodreads):
        assert seed_state(goodreads, goodreads) == 1
        assert load_state("default") is None


FORCE = {"force_sync": True}


def test_starts_with_what_is_being_read(sync):
    sync([book("1", "One"), book("2", "Two", shelf="to-read"), book("3", "Three", shelf="currently-reading")])
    assert FakeClient.added == ["Three", "One", "Two"]


def test_forcing_syncs_every_book_again(sync):
    sync(BOOKS)
    assert sync(BOOKS, FORCE).synced == 4


def test_forced_sync_carries_on_where_it_was_cut_short(sync):
    sync(BOOKS)
    sync(BOOKS, {**FORCE, "max_sync_items": 3})
    assert FakeClient.added == ["One", "Two", "Three"]
    sync(BOOKS, FORCE)
    assert FakeClient.added == ["Four", "One", "Two", "Three"]


def test_limit_leaves_the_rest_for_next_time(sync):
    sync(BOOKS)
    changed = [book(b["Book Id"], b["Title"], **{"My Rating": "4"}) for b in BOOKS]
    result = sync(changed, {"max_sync_items": 3})
    assert (result.synced, result.stopped) == (3, True)
    result = sync(changed, {"max_sync_items": 3})
    assert (result.synced, result.stopped) == (1, False)
    assert FakeClient.added == ["Four"]


def test_failed_books_are_retried_only_if_asked(sync):
    FakeClient.outcomes = {"Two": BookNotFoundError("no")}
    sync(BOOKS)
    sync(BOOKS, {"retry_failed_books": False})
    assert FakeClient.added == []
    sync(BOOKS)
    assert FakeClient.added == ["Two"]


def test_read_date_is_added_once(sync):
    def dune(**changes):
        return [book("1", "Dune", **{"Date Read": "2024/02/03", **changes})]

    sync(dune())
    sync(dune(**{"My Rating": "4"}))
    sync(dune(), FORCE)
    assert FakeClient.dates_added == ["2024/02/03"]
    sync(dune(**{"Date Read": "2026/05/06"}))  # Read it again
    assert FakeClient.dates_added == ["2024/02/03", "2026/05/06"]
    assert FakeClient.replacing[-1] == (None, "2024/02/03")


def test_read_date_that_was_not_saved_is_sent_next_time(sync):
    dune = [book("1", "Dune", **{"Date Read": "2024/02/03"})]
    FakeClient.can_add_dates = False
    sync(dune)
    FakeClient.can_add_dates = True
    sync(dune, FORCE)
    assert FakeClient.dates_added == ["2024/02/03"]


def test_dates_from_before_they_were_recorded(sync, tmp_path):
    """Records made by earlier versions don't say which date was sent."""
    dune = [book("1", "Dune", **{"Date Read": "2024/02/03"})]
    sync(dune)
    path = get_state_file("default")
    state = json.loads(path.read_text())
    del state["books"]["1"]["date_read"]
    path.write_text(json.dumps(state))
    FakeClient.dates_added = []
    sync(dune, FORCE)
    assert FakeClient.added == ["Dune"] and FakeClient.dates_added == []
