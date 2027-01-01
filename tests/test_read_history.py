"""Tests for deciding which of a book's reads should have the date from Goodreads."""

from datetime import date, timedelta

import pytest

from sync.read_history import Read, Step, choose_step, parse_date

WANTED = date(2024, 3, 9)
TODAY = date(2026, 12, 29)


def read(id, text="No date"):
    return Read(str(id), text)


RIGHT, TODAYS = read(1, "9 March 2024"), read(9, "29 December 2026")
OTHER, UNDATED = read(2, "5 May 2020"), read(3)
NOTHING = Step("nothing")


@pytest.mark.parametrize("text, started, finished", [
    ("27 June 2019", None, date(2019, 6, 27)),
    ("14 May 2026 to 3 November 2026", date(2026, 5, 14), date(2026, 11, 3)),
    ("Started 14 May 2026", None, None),
    ("14 May 2026 to present", None, None),
    ("May 2026", None, None),
    ("No date", None, None),
])
def test_dates_shown_by_storygraph(text, started, finished):
    assert (read(1, text).started, read(1, text).finished) == (started, finished)
    assert read(1, text).is_undated == (text == "No date")


@pytest.mark.parametrize("text, expected", [
    ("2024/03/09", WANTED), ("2024-3-9", WANTED), ("", None), ("2024", None), ("2024/13/01", None),
])
def test_goodreads_dates(text, expected):
    assert parse_date(text) == expected


@pytest.mark.parametrize("reads, facts, expected", [
    # Already right
    ([RIGHT], {}, NOTHING),
    ([OTHER, RIGHT, UNDATED], {"read_count": 5}, NOTHING),
    # The read we just added, or finished
    ([TODAYS], {"before": []}, Step("change", TODAYS)),
    ([OTHER, TODAYS], {"before": [OTHER]}, Step("change", TODAYS)),
    ([read(9, "1 May 2020 to 29 December 2026")], {"before": [read(9, "Started 1 May 2020")]},
     Step("change", read(9, "1 May 2020 to 29 December 2026"))),
    # The read we just added, when StoryGraph had the right one
    ([RIGHT, TODAYS], {"before": [RIGHT]}, Step("remove", TODAYS)),
    ([RIGHT, read(9, "9 March 2024")], {"before": [RIGHT]}, Step("remove", read(9, "9 March 2024"))),
    ([RIGHT, TODAYS], {"before": [RIGHT], "read_count": 2}, NOTHING),
    ([RIGHT, TODAYS], {"before": None}, NOTHING),  # Might not be ours
    # A read that an earlier sync added without its date
    ([TODAYS], {"copied_on": TODAY}, Step("change", TODAYS)),
    ([TODAYS], {"copied_on": TODAY + timedelta(days=1)}, Step("change", TODAYS)),
    ([TODAYS], {"copied_on": TODAY + timedelta(days=2)}, NOTHING),
    # Read again, according to Goodreads
    ([OTHER], {"read_count": 2, "earlier_date": date(2020, 5, 5)}, Step("add")),
    ([UNDATED], {"read_count": 2}, Step("add")),
    ([], {}, Step("add")),
    # Corrected on Goodreads
    ([OTHER, UNDATED], {"earlier_date": date(2020, 5, 5)}, Step("change", OTHER)),
    ([OTHER, UNDATED], {}, Step("change", UNDATED)),
    # Someone else's dates
    ([OTHER], {}, NOTHING),
    ([read(4, "May 2024")], {}, NOTHING),
])
def test_finds_the_read_that_goodreads_means(reads, facts, expected):
    assert choose_step(reads, WANTED, **facts) == expected


@pytest.mark.parametrize("reads, before, expected", [
    ([TODAYS], [], Step("change", TODAYS)),
    ([UNDATED], [], NOTHING),
    ([OTHER, TODAYS], [OTHER], Step("remove", TODAYS)),
    ([TODAYS], None, NOTHING),
    ([TODAYS], [TODAYS], NOTHING),
])
def test_without_a_date_on_goodreads(reads, before, expected):
    assert choose_step(reads, None, before=before) == expected
