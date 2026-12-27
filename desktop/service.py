"""What the app does, without any user interface: signing in and syncing."""

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import Event
from typing import Callable, Optional
from urllib.parse import urlparse

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, sync_playwright

from sync.browser import STEALTH_USER_AGENT
from sync.config import AccountConfig, Config
from sync.engine import SyncResult, sync_csv
from sync.exceptions import (
    GoodreadsExportError,
    LoginRequiredError,
    StoryGraphUploadError,
    SyncError,
)
from sync.goodreads import GoodreadsClient
from sync.logging_setup import setup_logging
from sync.main import seed_state
from sync.paths import state_dir
from sync.selectors import GoodreadsSelectors, StoryGraphSelectors
from sync.state import get_state_file
from sync.transform import validate_csv

from .browsers import NoBrowserError, open_browser

logger = logging.getLogger("sync.desktop")

ACCOUNT = "default"


class BadFileError(SyncError):
    """The user picked a file that isn't the export we asked for."""


# --- Signing in --------------------------------------------------------------------


def _goodreads_signed_in(page: Page) -> bool:
    url = urlparse(page.url)
    return (
        url.hostname == "www.goodreads.com"
        and not url.path.startswith(("/user/sign_in", "/user/sign_up", "/user/new", "/ap/"))
        and page.locator(GoodreadsSelectors.LOGGED_IN_INDICATOR).count() > 0
    )


def _storygraph_signed_in(page: Page) -> bool:
    url = urlparse(page.url)
    if url.hostname != "app.thestorygraph.com" or url.path.startswith("/users/"):
        return False
    content = page.content()
    return "/users/sign_out" in content or "Hi there," in content


@dataclass(frozen=True)
class Site:
    key: str
    name: str
    sign_in_url: str
    is_signed_in: Callable[[Page], bool]
    user_agent: Optional[str] = None

    @property
    def session_file(self) -> Path:
        # The same file GoodreadsClient and StoryGraphClient read
        return state_dir() / f"playwright_storage_{self.key}_{ACCOUNT}.json"


GOODREADS = Site(
    "goodreads", "Goodreads", GoodreadsSelectors.SIGN_IN_URL, _goodreads_signed_in, STEALTH_USER_AGENT
)
STORYGRAPH = Site(
    "storygraph", "StoryGraph", StoryGraphSelectors.LOGIN_URL, _storygraph_signed_in
)
SITES = (GOODREADS, STORYGRAPH)


def sign_in(site: Site, confirmed: Event, cancelled: Event, on_download: Callable[[], None]) -> bool:
    """
    Open a browser window and wait for the user to sign in to a site.

    The user signs in on the site itself, so two-factor codes and CAPTCHAs work
    and the app never sees a password. Only the resulting session is kept.

    Args:
        site: Where to sign in
        confirmed: Set when the user says they have signed in, in case we can't tell
        cancelled: Set to give up
        on_download: Called if a browser has to be downloaded first

    Returns:
        True once signed in, False if the user closed the window or cancelled
    """
    setup_logging()
    with sync_playwright() as playwright:
        browser = open_browser(playwright, headless=False, on_download=on_download)
        saved = site.session_file
        context = browser.new_context(
            no_viewport=True,
            user_agent=site.user_agent,
            storage_state=str(saved) if saved.exists() else None,
        )
        context.new_page().goto(site.sign_in_url)
        logger.info(f"Waiting for the user to sign in to {site.name}")

        while not cancelled.is_set():
            pages = context.pages
            if not pages or not browser.is_connected():
                logger.info("The sign-in window was closed")
                return False
            try:
                if confirmed.is_set() or any(site.is_signed_in(page) for page in pages):
                    pages[-1].wait_for_timeout(1500)  # Let the last cookies arrive
                    context.storage_state(path=str(saved))
                    logger.info(f"Signed in to {site.name}")
                    return True
            except BrowserError as e:
                logger.debug(f"Page changed while checking it: {e}")
            try:
                pages[0].wait_for_timeout(500)
            except BrowserError:
                pass  # That page was closed; look again
        return False


# --- Syncing -----------------------------------------------------------------------


class FirstSync(Enum):
    """What is already on StoryGraph the first time someone syncs."""

    COPY_ALL = "copy_all"
    ONLY_NEW = "only_new"
    COMPARE = "compare"


@dataclass
class SyncRequest:
    goodreads_csv: Optional[str] = None  # Use this export instead of downloading one
    first_sync: Optional[FirstSync] = None
    storygraph_csv: Optional[str] = None  # For FirstSync.COMPARE


def history_file() -> Path:
    """Records which books have been copied."""
    return get_state_file(ACCOUNT)


def has_synced_before() -> bool:
    return history_file().exists()


def run_sync(
    request: SyncRequest,
    on_stage: Callable[[str], None],
    on_progress: Callable[[int, int, str], None],
    should_stop: Callable[[], bool],
) -> SyncResult:
    """
    Bring StoryGraph up to date with Goodreads.

    Args:
        request: What to sync and how
        on_stage: Called with a description of each step
        on_progress: Called with (position, total, title) before each book
        should_stop: Return True to stop at the next safe point

    Raises:
        SyncError: If the sync could not finish. Use explain() to describe it.
    """
    setup_logging()
    if request.goodreads_csv:
        _check_export(request.goodreads_csv, "Book Id", "Goodreads")
    if request.storygraph_csv:
        _check_export(request.storygraph_csv, "ISBN/UID", "StoryGraph")

    account = AccountConfig(ACCOUNT, "", "", "", "")
    config = Config([account])

    on_stage("Getting ready…")
    with sync_playwright() as playwright:
        browser = open_browser(
            playwright,
            headless=False,  # Goodreads turns away hidden browsers
            on_download=lambda: on_stage("Downloading a browser to work with. This only happens once…"),
        )

        csv_path = request.goodreads_csv
        if not csv_path:
            on_stage("Getting your library from Goodreads. This can take a few minutes…")
            client = GoodreadsClient(browser, "", "", ACCOUNT)
            try:
                client.login()
                csv_path = client.export_library()
            finally:
                client.close()
        validate_csv(csv_path)

        if should_stop():
            return SyncResult(stopped=True)

        on_stage("Checking what's changed…")
        if request.first_sync in (FirstSync.ONLY_NEW, FirstSync.COMPARE):
            existing = request.storygraph_csv if request.first_sync is FirstSync.COMPARE else None
            if seed_state(csv_path, existing, ACCOUNT) != 0:
                raise SyncError("Could not work out which books are already on StoryGraph")

        return sync_csv(
            csv_path,
            account,
            config,
            logger,
            get_browser=lambda: browser,
            on_progress=lambda i, total, book: on_progress(i, total, book.title),
            should_stop=should_stop,
        )


def _check_export(path: str, expected_column: str, site_name: str) -> None:
    """Catch the wrong file being chosen before spending minutes on the sync."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            if expected_column in f.readline():
                return
    except (OSError, UnicodeDecodeError) as e:
        logger.warning(f"Could not read {path}: {e}")
    raise BadFileError(
        f"That doesn't look like a {site_name} export. "
        f"Choose the file you downloaded from {site_name}, then try again."
    )


# --- Explaining problems --------------------------------------------------------------

_OFFLINE_CODES = (
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_NETWORK_CHANGED",
    "ERR_NETWORK_IO_SUSPENDED",
    "ERR_CONNECTION_",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_TIMED_OUT",
)


def explain(error: BaseException) -> str:
    """Describe an error in words that help someone who isn't technical."""
    text = str(error)
    if isinstance(error, BadFileError):
        return text
    if isinstance(error, LoginRequiredError):
        return f"{error.service} has signed you out. Sign in again above, then sync."
    if "has been closed" in text:
        return (
            "The browser window was closed, so the sync stopped. The books copied so far are "
            "saved. Click Sync Now to carry on, and leave the window open this time."
        )
    if any(code in text for code in _OFFLINE_CODES):
        return "Couldn't connect. Check your internet connection, then try again."
    if isinstance(error, NoBrowserError):
        return (
            "This app needs a browser to work with and couldn't download one. "
            "Install Google Chrome, then try again."
        )
    if isinstance(error, GoodreadsExportError):
        if "timed out after" in text:
            return (
                "Goodreads is taking a long time to prepare your library. "
                "Try again in about 10 minutes."
            )
        return (
            "Couldn't get your library from Goodreads. Try again in a little while. If it keeps "
            "happening, download the export from Goodreads yourself and use "
            "File > Sync from a Goodreads Export File."
        )
    if isinstance(error, StoryGraphUploadError):
        return (
            "StoryGraph stopped responding. The books copied so far are saved, "
            "so try again in a little while to do the rest."
        )
    return "Something went wrong. Try again, and if it keeps happening use Help > Report a Problem."
