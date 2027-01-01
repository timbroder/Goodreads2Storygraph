"""The part of a sync shared by the command line and the desktop app.

Takes a Goodreads CSV export and brings StoryGraph up to date with it.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from playwright.sync_api import Browser
from playwright.sync_api import Error as BrowserError

from .config import AccountConfig, Config
from .exceptions import BookNotFoundError, BookSyncError, StoryGraphUploadError
from .models import BookRecord
from .state import (
    calculate_csv_hash,
    compute_delta,
    is_date_sent,
    load_state,
    mark_book_failed,
    mark_book_synced,
    save_state,
    should_skip_upload,
    unsent_date_day,
)
from .storygraph import StoryGraphClient
from .transform import count_books, parse_csv_to_books

# Give up when this many books in a row fail because the page would not load.
# Those books are not marked as failed, so the next sync tries them again.
MAX_CONSECUTIVE_BROWSER_ERRORS = 3

ProgressCallback = Callable[[int, int, BookRecord], None]
StopCallback = Callable[[], bool]


@dataclass
class SyncResult:
    """What happened during a sync."""

    synced: int = 0
    failed: List[Tuple[BookRecord, str]] = field(default_factory=list)
    skipped: int = 0  # page would not load; tried again next time
    stopped: bool = False  # before every book was dealt with


def sync_csv(
    csv_path: str,
    account: AccountConfig,
    config: Config,
    logger: logging.Logger,
    get_browser: Callable[[], Browser],
    on_progress: Optional[ProgressCallback] = None,
    should_stop: Optional[StopCallback] = None,
) -> SyncResult:
    """
    Sync the new and changed books in a validated Goodreads CSV to StoryGraph.

    Args:
        csv_path: Goodreads export
        account: Account to sync
        config: Sync settings
        logger: Where to log
        get_browser: Returns the browser to use. Only called if there are books to sync.
        on_progress: Called with (position, total, book) before each book
        should_stop: Checked between books; return True to end the sync early

    Returns:
        SyncResult with the outcome for each book that was attempted
    """
    prefix = f"[{account.name}]"
    book_count = count_books(csv_path)

    # Fast path: skip if the CSV is completely unchanged
    _log_heading(logger, f"{prefix} Check for changes")
    skip, reason = should_skip_upload(csv_path, account.name, config.force_sync)
    if skip:
        logger.info(f"{prefix} Skipping sync: {reason}")
        return SyncResult()
    logger.info(f"{prefix} {reason}")

    csv_books = parse_csv_to_books(csv_path)
    state = load_state(account.name)
    max_retries = config.max_retries if config.retry_failed_books else 0
    delta = compute_delta(csv_books, state, max_retries=max_retries)
    books = _least_recent_first(csv_books, state) if config.force_sync else delta.sync_books
    if not config.force_sync:
        # A long sync may be stopped early, so start with what matters most
        books.sort(key=lambda book: book.exclusive_shelf != "currently-reading")
    logger.info(f"{prefix} Delta: "
                f"{len(delta.new_books)} new, "
                f"{len(delta.changed_books)} changed, "
                f"{delta.unchanged_count} unchanged, "
                f"{len(delta.removed_book_ids)} removed from Goodreads (kept on StoryGraph), "
                f"{len(delta.retryable_books)} retryable")

    result = SyncResult()
    if not books:
        logger.info(f"{prefix} No books to sync")
    elif config.dry_run:
        _log_heading(logger, f"{prefix} DRY RUN: Would sync {len(books)} books")
        for book in books[:20]:
            logger.info(f"{prefix}   - {book.title} by {book.author} [{book.exclusive_shelf}]")
        if len(books) > 20:
            logger.info(f"{prefix}   ... and {len(books) - 20} more")
    else:
        is_limited = bool(config.max_sync_items) and len(books) > config.max_sync_items
        if is_limited:
            logger.info(f"{prefix} Limiting to {config.max_sync_items} books (of {len(books)})")
            books = books[:config.max_sync_items]

        _log_heading(logger, f"{prefix} Sync {len(books)} books to StoryGraph")
        client = StoryGraphClient(
            get_browser(), account.storygraph_email, account.storygraph_password, account.name
        )
        try:
            client.login()
            result = _sync_books(
                client, books, (state or {}).get("books", {}), account.name, config, logger,
                on_progress, should_stop,
            )
            result.stopped = result.stopped or is_limited
        finally:
            client.close()
        logger.info(f"{prefix} Sync results: {result.synced} synced, {len(result.failed)} failed")

    # Remembering this CSV lets the next run skip it, so only do that once every
    # book in it has been dealt with.
    if result.stopped or result.skipped:
        logger.info(f"{prefix} Not finished; the next sync will pick up the rest")
    else:
        save_state(
            csv_hash=calculate_csv_hash(csv_path), book_count=book_count, account_name=account.name
        )
        logger.info(f"{prefix} State updated")
    return result


def _least_recent_first(csv_books: Dict[str, BookRecord], state: Optional[dict]) -> List[BookRecord]:
    """Order every book so that a full sync which was cut short carries on where it left off."""
    synced = (state or {}).get("books", {})
    failed = (state or {}).get("failed_books", {})

    def last_tried(book: BookRecord) -> str:
        return max(
            synced.get(book.book_id, {}).get("last_synced", ""),
            failed.get(book.book_id, {}).get("last_attempt", ""),
        )

    return sorted(csv_books.values(), key=last_tried)


def _sync_books(
    client: StoryGraphClient,
    books: List[BookRecord],
    synced_before: Dict[str, dict],
    account_name: str,
    config: Config,
    logger: logging.Logger,
    on_progress: Optional[ProgressCallback],
    should_stop: Optional[StopCallback],
) -> SyncResult:
    prefix = f"[{account_name}]"
    result = SyncResult()
    browser_errors = 0

    for i, book in enumerate(books, 1):
        if should_stop and should_stop():
            logger.info(f"{prefix} Stopped before book {i} of {len(books)}")
            result.stopped = True
            break

        logger.info(f"{prefix} [{i}/{len(books)}] {book.title}")
        if on_progress:
            on_progress(i, len(books), book)

        try:
            before = synced_before.get(book.book_id)
            date_sent = is_date_sent(book, before)
            date_sent = client.add_book(
                book,
                send_date=not date_sent,
                copied_on=unsent_date_day(before),
                earlier_date=(before or {}).get("date_read", ""),
                # Without a hash, it's being sent again for another reason
                is_changed=(before or {}).get("row_hash", "") not in ("", book.row_hash()),
            ) or date_sent
            if date_sent:
                date_read = book.date_read
            else:
                date_read = (before or {}).get("date_read", "")
            mark_book_synced(account_name, book.book_id, book.row_hash(), date_read)
            result.synced += 1
            browser_errors = 0
        except BookNotFoundError:
            mark_book_failed(account_name, book.book_id, book.row_hash(), "not found")
            result.failed.append((book, "not found"))
            browser_errors = 0
            logger.warning(f"{prefix} Not found on StoryGraph: {book.title}")
        except BookSyncError as e:
            mark_book_failed(account_name, book.book_id, book.row_hash(), str(e))
            result.failed.append((book, str(e)))
            logger.error(f"{prefix} Failed to sync: {book.title}: {e}")
        except BrowserError as e:
            browser_errors += 1
            result.skipped += 1
            logger.warning(f"{prefix} Page did not load for {book.title}: {e}")
            if browser_errors >= MAX_CONSECUTIVE_BROWSER_ERRORS:
                raise StoryGraphUploadError(f"StoryGraph stopped responding: {e}") from e

        # Rate limiting delay (skip after last book)
        if i < len(books):
            client.wait_with_jitter(config.sync_delay_min, config.sync_delay_max, should_stop)

    return result


def _log_heading(logger: logging.Logger, text: str) -> None:
    logger.info("-" * 60)
    logger.info(text)
    logger.info("-" * 60)
