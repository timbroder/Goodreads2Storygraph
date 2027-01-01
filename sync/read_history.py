"""The list of times someone has read a book, which StoryGraph keeps for each book.

Marking a book as read adds a read by itself. So to copy a date from Goodreads, we
correct the read that's already there. Adding another would list the book twice.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, List, NamedTuple, Optional

from playwright.sync_api import Page

from .selectors import StoryGraphSelectors

logger = logging.getLogger("sync.storygraph")

_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_DATE = re.compile(r"(\d{1,2}) ([A-Za-z]+) (\d{4})")

# These fetch pages in the background, so nothing on screen can be in the way of a click
_LOAD = """async url => {
    const response = await fetch(url);
    if (!response.ok) return null;
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const form = page.querySelector('#new_read_instance');
    if (!form) return null;
    return {
        addLabel: form.querySelector('[type=submit]')?.value || '',
        reads: [...page.querySelectorAll('a[href*="/remove-reread"]')].map(link => ({
            id: new URL(link.getAttribute('href'), location.origin).searchParams.get('read_instance_id'),
            text: link.parentElement.previousElementSibling?.textContent.replace(/\\s+/g, ' ').trim() || '',
        })),
    };
}"""

# StoryGraph sends the form for changing a read inside a <template>
_SUBMIT_FORM = """async ({url, selector, values}) => {
    const response = await fetch(url);
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const form = [page, ...[...page.querySelectorAll('template')].map(t => t.content)]
        .map(part => part.querySelector(selector)).find(Boolean);
    if (!form) return false;
    const fields = new FormData(form);
    for (const [name, value] of Object.entries(values)) {
        if (!form.querySelector(`[name="${name}"]`)) return false;
        fields.set(name, value);
    }
    const saved = await fetch(form.getAttribute('action'), {method: 'POST', body: new URLSearchParams(fields)});
    return saved.ok;
}"""

_REMOVE = """async ({url, id}) => {
    const response = await fetch(url);
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const link = page.querySelector(`a[data-method="delete"][href*="/remove-reread"][href$="read_instance_id=${id}"]`);
    const token = page.querySelector('meta[name="csrf-token"]')?.content;
    // Removing a book's "final" read takes the book out of the library
    if (!link || !token || link.getAttribute('href').includes('final=')) return false;
    const removed = await fetch(link.getAttribute('href'), {
        method: 'POST', body: new URLSearchParams({_method: 'delete', authenticity_token: token}),
    });
    return removed.ok;
}"""


@dataclass(frozen=True)
class Read:
    """One time someone read a book. `text` is its dates as StoryGraph shows them."""

    id: str
    text: str

    @property
    def is_undated(self) -> bool:
        return self.text.lower() in ("no date", "no read date")

    @property
    def started(self) -> Optional[date]:
        dates = self._dates()
        return dates[0] if len(dates) == 2 else None

    @property
    def finished(self) -> Optional[date]:
        dates = self._dates()
        # With any other words, a lone date may be when it was started
        return dates[-1] if len(dates) == 2 or _DATE.fullmatch(self.text) else None

    def _dates(self) -> List[date]:
        found = []
        for day, month, year in _DATE.findall(self.text):
            if month.lower() in _MONTHS:
                found.append(date(int(year), _MONTHS.index(month.lower()) + 1, int(day)))
        return found


class Step(NamedTuple):
    """What to do to a book's reads: "nothing", "change", "add" or "remove"."""

    action: str
    read: Optional[Read] = None


def parse_date(text: str) -> Optional[date]:
    """Read a date from Goodreads, such as 2024/01/31."""
    try:
        year, month, day = (int(part) for part in text.replace("/", "-").strip().split("-"))
        return date(year, month, day)
    except ValueError:
        return None


def choose_step(
    reads: List[Read],
    finished: Optional[date],
    read_count: int = 1,
    before: Optional[List[Read]] = None,
    copied_on: Optional[date] = None,
    earlier_date: Optional[date] = None,
) -> Step:
    """
    Decide how to make a book's reads agree with Goodreads.

    Leaves alone any read that isn't known to be the one Goodreads means.

    Args:
        reads: The book's reads on StoryGraph now
        finished: When the book was finished according to Goodreads, or None if it doesn't say
        read_count: How many times the book has been read according to Goodreads
        before: The reads from before we marked the book as read, if we just did
        copied_on: The day we marked it as read, if that was earlier and its date wasn't saved
        earlier_date: The date Goodreads had the last time we copied the book
    """
    read_count = max(1, read_count)
    ids_before = {read.id for read in before or []}
    added = [read for read in reads if before is not None and read.id not in ids_before]

    # Marking it as read added a read, but StoryGraph already had the right one
    if len(added) == 1 and len(reads) > read_count:
        others = [read for read in reads if read != added[0]]
        if others and (finished is None or any(read.finished == finished for read in others)):
            return Step("remove", added[0])

    if finished is None:
        # StoryGraph uses today's date if it isn't told another
        dated = [read for read in added if read.finished]
        return Step("change", dated[0]) if dated else Step("nothing")

    if any(read.finished == finished for read in reads):
        return Step("nothing")

    ours = [read for read in reads if before is not None and read not in before]
    if not ours and copied_on:
        nearby = {copied_on + timedelta(days=n) for n in (-1, 0, 1)}  # Time zones differ
        ours = [read for read in reads if read.finished in nearby]
    if ours:
        return Step("change", max(ours, key=lambda read: int(read.id)))

    if len(reads) < read_count:
        return Step("add")

    same_as_before = [read for read in reads if earlier_date and read.finished == earlier_date]
    undated = [read for read in reads if read.is_undated]
    for candidates in (same_as_before, undated):
        if candidates:
            return Step("change", candidates[0])
    return Step("nothing")


class ReadHistory:
    """Reads and changes the reads of a book. The page must be on StoryGraph and signed in."""

    def __init__(self, page: Page):
        self.page = page

    def load(self, uuid: str) -> Optional[List[Read]]:
        """Get a book's reads, or None if the page isn't as expected."""
        found = self.page.evaluate(_LOAD, self._url(uuid))
        if found is None:
            return None
        reads = [Read(**read) for read in found["reads"]]
        if not reads and "reread" in found["addLabel"].lower():
            return None  # It has been read, so the page must have changed
        if not all(read.id and read.id.isdigit() for read in reads):
            return None
        return reads

    def apply(self, uuid: str, step: Step, finished: Optional[date]) -> bool:
        """Carry out a step, then check that it worked."""
        if step.action == "nothing":
            return True
        if step.action == "remove":
            done = self.page.evaluate(_REMOVE, {"url": self._url(uuid), "id": step.read.id})
        elif step.action == "add":
            done = self._submit(self._url(uuid), "#new_read_instance", "new_read_instance", finished)
        else:
            url = f"{StoryGraphSelectors.BASE_URL}/read_instances/{step.read.id}/edit?book_id={uuid}"
            started = step.read.started
            forget_start = started is not None and (finished is None or started > finished)
            done = self._submit(
                url, f"#edit_read_instance_{step.read.id}", "read_instance", finished, forget_start
            )
        reads = self.load(uuid) if done else None
        if reads is None:
            return False
        if step.action == "remove":
            return all(read.id != step.read.id for read in reads)
        if finished is None:
            return any(read.id == step.read.id and not read.finished for read in reads)
        return any(read.finished == finished for read in reads)

    def _submit(
        self, url: str, selector: str, prefix: str, finished: Optional[date], forget_start: bool = False
    ) -> bool:
        values: Dict[str, str] = {
            f"{prefix}[{part}]": str(getattr(finished, part)) if finished else ""
            for part in ("day", "month", "year")
        }
        if forget_start:
            values.update({f"{prefix}[start_{part}]": "" for part in ("day", "month", "year")})
        return self.page.evaluate(_SUBMIT_FORM, {"url": url, "selector": selector, "values": values})

    @staticmethod
    def _url(uuid: str) -> str:
        return f"{StoryGraphSelectors.READ_INSTANCES_URL}?book_id={uuid}"
