"""Main entry point for Goodreads to StoryGraph sync."""

import argparse
import logging
import re
import sys
from playwright.sync_api import Browser, sync_playwright

from .config import AccountConfig, Config, load_config
from .engine import sync_csv
from .exceptions import (
    GoodreadsExportError,
    StateError,
    StoryGraphUploadError,
    SyncError,
)
from .browser import launch_browser
from .goodreads import GoodreadsClient
from .isbn_lookup import enrich_csv_with_isbns
from .logging_setup import setup_logging
from .models import BookRecord
from .state import calculate_csv_hash, load_state, save_state
from .transform import count_books, parse_csv_to_books, validate_csv


def sync_account(account: AccountConfig, config: Config, browser: Browser, logger: logging.Logger) -> bool:
    """
    Sync a single account from Goodreads to StoryGraph.

    Uses delta detection to find new/changed books, then syncs them
    individually via Playwright browser automation.

    Returns:
        True if sync succeeded, False if failed
    """
    account_prefix = f"[{account.name}]"

    try:
        logger.info("=" * 60)
        logger.info(f"{account_prefix} Starting sync")
        logger.info("=" * 60)

        # Display current state
        try:
            state = load_state(account.name)
            if state:
                logger.info(f"{account_prefix} Last sync: {state.get('last_sync_timestamp', 'unknown')}")
                logger.info(f"{account_prefix} Last book count: {state.get('last_book_count', 'unknown')}")
                synced_count = len(state.get("books", {}))
                failed_count = len(state.get("failed_books", {}))
                logger.info(f"{account_prefix} Books tracked: {synced_count} synced, {failed_count} failed")
        except StateError as e:
            logger.warning(f"{account_prefix} Could not load state: {e}")

        # Step 1: Export from Goodreads
        logger.info("-" * 60)
        logger.info(f"{account_prefix} STEP 1: Export from Goodreads")
        logger.info("-" * 60)

        goodreads_client = GoodreadsClient(
            browser,
            account.goodreads_email,
            account.goodreads_password,
            account.name
        )
        goodreads_client.login()
        csv_path = goodreads_client.export_library()
        goodreads_client.close()
        logger.info(f"{account_prefix} Export complete: {csv_path}")

        # Step 2: Validate CSV
        logger.info("-" * 60)
        logger.info(f"{account_prefix} STEP 2: Validate CSV")
        logger.info("-" * 60)

        validate_csv(csv_path)
        logger.info(f"{account_prefix} CSV validated: {count_books(csv_path)} books found")

        # Step 2b: Enrich ISBNs if enabled
        if config.enrich_isbns:
            logger.info("-" * 60)
            logger.info(f"{account_prefix} STEP 2b: Enrich missing ISBNs")
            logger.info("-" * 60)
            books_without_isbn, isbns_found, cache_hits = enrich_csv_with_isbns(csv_path)
            if books_without_isbn > 0:
                logger.info(f"{account_prefix} Books without ISBN: {books_without_isbn}")
                logger.info(f"{account_prefix} ISBNs found: {isbns_found} ({cache_hits} from cache)")
            else:
                logger.info(f"{account_prefix} All books already have ISBNs")

        # Step 3: Sync what changed
        sync_csv(csv_path, account, config, logger, get_browser=lambda: browser)

        logger.info("=" * 60)
        logger.info(f"{account_prefix} Sync complete")
        logger.info("=" * 60)
        return True

    except GoodreadsExportError as e:
        logger.error(f"{account_prefix} Goodreads export failed: {e}")
        return False
    except StoryGraphUploadError as e:
        logger.error(f"{account_prefix} StoryGraph error: {e}")
        return False
    except StateError as e:
        logger.error(f"{account_prefix} State error: {e}")
        return False
    except Exception as e:
        logger.exception(f"{account_prefix} Unexpected error: {e}")
        return False


def sync_from_csv(csv_path: str, account_name: str = "default") -> int:
    """
    Run the sync using a local Goodreads CSV, skipping the Goodreads export step.

    This is useful for local testing or when Goodreads login is broken.
    Reads StoryGraph credentials from config to perform the actual sync.
    """
    import os
    os.environ.setdefault("DRY_RUN", "false")

    try:
        config = load_config()
        logger, run_log_path = setup_logging(config.log_level)
        logger.info(f"Syncing from local CSV: {csv_path}")

        # Find the account
        account = None
        for acc in config.accounts:
            if acc.name == account_name:
                account = acc
                break
        if not account:
            account = config.accounts[0]
            logger.info(f"Using account: {account.name}")

        # Validate CSV
        validate_csv(csv_path)
        logger.info(f"CSV validated: {count_books(csv_path)} books")

        with sync_playwright() as playwright:
            sync_csv(
                csv_path, account, config, logger,
                get_browser=lambda: launch_browser(playwright, headless=config.headless),
            )
        return 0

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def main() -> int:
    """
    Main sync workflow supporting multiple accounts.

    Returns:
        Exit code (0 if all accounts succeeded, 1 if any failed)
    """
    logger = None
    try:
        config = load_config()
        logger, run_log_path = setup_logging(config.log_level)

        logger.info("=" * 60)
        logger.info("Starting Goodreads → StoryGraph sync")
        logger.info(f"Run log: {run_log_path}")
        logger.info(f"Accounts to sync: {len(config.accounts)}")
        logger.info("=" * 60)

        if config.dry_run:
            logger.info("DRY RUN MODE - Will export and compute delta but not sync")
        if config.force_sync:
            logger.info("FORCE SYNC MODE - Will sync even if unchanged")

        if config.enrich_isbns:
            logger.info("ISBN ENRICHMENT - Will look up missing ISBNs via API")

        # Initialize Playwright
        logger.info("Initializing browser")
        with sync_playwright() as playwright:
            browser = launch_browser(playwright, headless=config.headless)

            try:
                results = {}
                for account in config.accounts:
                    success = sync_account(account, config, browser, logger)
                    results[account.name] = success

                # Summary
                logger.info("")
                logger.info("=" * 60)
                logger.info("SYNC SUMMARY")
                logger.info("=" * 60)

                successful = [name for name, success in results.items() if success]
                failed = [name for name, success in results.items() if not success]

                logger.info(f"Total accounts: {len(results)}")
                logger.info(f"Successful: {len(successful)}")
                if successful:
                    for name in successful:
                        logger.info(f"  ✓ {name}")

                logger.info(f"Failed: {len(failed)}")
                if failed:
                    for name in failed:
                        logger.error(f"  ✗ {name}")

                logger.info("=" * 60)
                return 0 if not failed else 1

            finally:
                browser.close()

    except SyncError as e:
        if logger:
            logger.error(f"Configuration error: {e}")
        else:
            print(f"Configuration error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        if logger:
            logger.exception(f"Unexpected error: {e}")
        else:
            print(f"Unexpected error: {e}", file=sys.stderr)
        return 1


def _title_key(title: str) -> str:
    """Normalize a title for matching.

    Goodreads appends the series, as in "Dune (Dune, #1)"; StoryGraph doesn't.
    """
    return re.sub(r"\s*\([^)]*#[^)]*\)\s*$", "", title).strip().lower()


# How far along a book is, by its StoryGraph "Read Status"
_PROGRESS = {"to-read": 0, "currently-reading": 1, "did-not-finish": 2, "read": 2}


def _load_storygraph_books(storygraph_csv: str) -> tuple[dict, dict]:
    """
    Parse a StoryGraph export CSV.

    Returns:
        Tuple of (books by ISBN, books by normalized title), where each book is its
        status and the dates it was finished. If a book is there more than once, it has
        the status that is furthest along, and all the dates.

    Raises:
        SyncError: If the file is not a StoryGraph export
    """
    import csv
    isbns = {}
    titles = {}

    def add(books: dict, key: str, status: str, dates: set) -> None:
        known_status, known_dates = books.get(key, (status, set()))
        further = max(known_status, status, key=lambda s: _PROGRESS.get(s, -1))
        books[key] = (further, known_dates | dates)

    with open(storygraph_csv, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        # A Goodreads export also has titles, so using one here by mistake would
        # mark every book as already copied.
        if "ISBN/UID" not in (reader.fieldnames or []):
            raise SyncError(f"Not a StoryGraph export: {storygraph_csv}")
        for row in reader:
            isbn = row.get("ISBN/UID", "").strip()
            title = row.get("Title", "").strip()
            status = (row.get("Read Status") or "").strip().lower().replace(" ", "-")
            # Each is a date, or the dates it was started and finished with "-" between them
            dates = {d.split("-")[-1].strip() for d in (row.get("Dates Read") or "").split(",") if d.strip()}
            if isbn:
                add(isbns, isbn, status, dates)
            if title:
                add(titles, _title_key(title), status, dates)
    return isbns, titles


def _is_behind(book: BookRecord, storygraph_status: str) -> bool:
    """
    Check whether a book is further along on Goodreads than on StoryGraph.

    Never true the other way round, so that books someone has finished on StoryGraph
    aren't put back. Statuses we don't know, such as paused, are left alone.
    """
    if storygraph_status not in _PROGRESS:
        return False
    return _PROGRESS[book.storygraph_shelf().replace(" ", "-")] > _PROGRESS[storygraph_status]


def seed_state(goodreads_csv: str, storygraph_csv: str = None, account_name: str = "default") -> int:
    """
    Seed the state file by comparing Goodreads and StoryGraph exports.

    If a StoryGraph CSV is provided, only books found on both platforms
    (matched by ISBN or title) are marked as synced. Unmatched Goodreads
    books, books that are further along on Goodreads, and books whose read date
    couldn't be copied before, are left to be synced on the next run.

    If no StoryGraph CSV is provided, ALL Goodreads books are marked as
    synced (use this only if you're sure everything is already on StoryGraph).

    Args:
        goodreads_csv: Path to a Goodreads CSV export
        storygraph_csv: Path to a StoryGraph CSV export (from /user-export)
        account_name: Account name to seed state for

    Returns:
        Exit code (0 on success, 1 on failure)
    """
    try:
        validate_csv(goodreads_csv)
        csv_books = parse_csv_to_books(goodreads_csv)
        csv_hash = calculate_csv_hash(goodreads_csv)

        # Load StoryGraph data for comparison if provided
        sg_isbns = {}
        sg_titles = {}
        if storygraph_csv:
            sg_isbns, sg_titles = _load_storygraph_books(storygraph_csv)
            print(f"StoryGraph export: {len(sg_isbns)} books with ISBN, {len(sg_titles)} total")

        # Build per-book state
        synced_before = (load_state(account_name) or {}).get("books", {})
        books_synced = {}
        books_new = []
        behind = undated = 0
        for book_id, book in csv_books.items():
            if storygraph_csv:
                # Check if this book exists on StoryGraph
                status, dates = None, set()
                if book.isbn13 and book.isbn13 in sg_isbns:
                    status, dates = sg_isbns[book.isbn13]
                elif book.isbn and book.isbn in sg_isbns:
                    status, dates = sg_isbns[book.isbn]
                elif _title_key(book.title) in sg_titles:
                    status, dates = sg_titles[_title_key(book.title)]

                if status is None:
                    books_new.append(book)
                elif _is_behind(book, status):
                    books_new.append(book)
                    behind += 1
                elif (
                    book.exclusive_shelf == status == "read"
                    and book.date_read and book.date_read not in dates
                    and synced_before.get(book_id, {}).get("date_read") == ""
                ):
                    books_new.append(book)  # We couldn't copy its date before
                    undated += 1
                else:
                    books_synced[book_id] = {
                        "row_hash": book.row_hash(),
                        "last_synced": "seeded",
                        "status": "synced",
                    }
                    if book.date_read and book.date_read in dates:
                        books_synced[book_id]["date_read"] = book.date_read
                    elif "date_read" in synced_before.get(book_id, {}):
                        books_synced[book_id]["date_read"] = synced_before[book_id]["date_read"]
            else:
                # No StoryGraph CSV — mark everything as synced
                books_synced[book_id] = {
                    "row_hash": book.row_hash(),
                    "last_synced": "seeded",
                    "status": "synced",
                }

        already_there = len(books_synced)
        for book in books_new:
            # Without a hash it's sent again, but not with a date StoryGraph already has
            before = synced_before.get(book.book_id, {})
            if "date_read" in before:
                books_synced[book.book_id] = {**before, "row_hash": ""}

        save_state(
            csv_hash=csv_hash,
            book_count=len(csv_books),
            account_name=account_name,
            books=books_synced,
            failed_books={},
        )

        logging.getLogger("sync").info(
            f"[{account_name}] Compared {len(csv_books)} books: {already_there} already there, "
            f"{behind} on an earlier shelf, {undated} without their read date, "
            f"{len(books_new) - behind - undated} missing"
        )
        print(f"\nGoodreads books: {len(csv_books)}")
        print(f"Marked as synced: {already_there}")
        print(f"New (will sync next run): {len(books_new)}")
        print(f"CSV hash: {csv_hash}")

        if books_new and len(books_new) <= 20:
            print(f"\nNew books to sync:")
            for b in books_new:
                print(f"  - {b.title} by {b.author}")
        elif books_new:
            print(f"\nFirst 20 new books to sync:")
            for b in books_new[:20]:
                print(f"  - {b.title} by {b.author}")
            print(f"  ... and {len(books_new) - 20} more")

        return 0

    except Exception as e:
        print(f"Error seeding state: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Goodreads to StoryGraph sync")
    parser.add_argument(
        "--seed-state",
        metavar="GOODREADS_CSV",
        help="Seed state from a Goodreads CSV export",
    )
    parser.add_argument(
        "--storygraph-csv",
        metavar="STORYGRAPH_CSV",
        help="StoryGraph export CSV (from /user-export) for comparison. "
             "Only books found on both platforms are marked as synced.",
    )
    parser.add_argument(
        "--csv",
        metavar="CSV_PATH",
        help="Use a local Goodreads CSV instead of exporting from Goodreads. "
             "Skips the Goodreads login/export step entirely.",
    )
    parser.add_argument(
        "--account",
        default="default",
        help="Account name to operate on (default: 'default')",
    )

    args = parser.parse_args()

    if args.seed_state:
        sys.exit(seed_state(args.seed_state, args.storygraph_csv, args.account))
    elif args.csv:
        sys.exit(sync_from_csv(args.csv, args.account))
    else:
        sys.exit(main())
