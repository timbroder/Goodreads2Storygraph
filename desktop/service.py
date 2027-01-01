"""What the app does, without any user interface: signing in and syncing."""

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import Event
from typing import Callable, List, Optional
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

from . import passwords
from .browsers import NoBrowserError, open_browser
from .storage import Account

logger = logging.getLogger("sync.desktop")


class BadFileError(SyncError):
    """The user picked a file that isn't the export we asked for."""


class PasswordRejectedError(LoginRequiredError):
    """The saved password didn't get us in. It may be wrong, or the site may want more."""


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

    def session_file(self, account: Account) -> Path:
        # The same file GoodreadsClient and StoryGraphClient read
        return state_dir() / f"playwright_storage_{self.key}_{account.id}.json"


GOODREADS = Site(
    "goodreads", "Goodreads", GoodreadsSelectors.SIGN_IN_URL, _goodreads_signed_in, STEALTH_USER_AGENT
)
STORYGRAPH = Site(
    "storygraph", "StoryGraph", StoryGraphSelectors.LOGIN_URL, _storygraph_signed_in
)
SITES = (GOODREADS, STORYGRAPH)


# --- Accounts ----------------------------------------------------------------------


def is_connected(account: Account, site: Site) -> bool:
    """Whether we have a way in to a site, as far as we know."""
    has_way_in = site.key in account.saved_passwords or site.session_file(account).exists()
    return has_way_in and site.key not in account.needs_sign_in


def is_ready(account: Account) -> bool:
    return all(is_connected(account, site) for site in SITES)


def set_login(account: Account, site: Site, email: str, password: str) -> None:
    """
    Change the email and password an account uses for a site.

    Args:
        email: Empty to forget the login
        password: Empty to keep the saved one

    Raises:
        KeyringError: If the password could not be saved
    """
    old_email = account.emails.get(site.key, "")
    if email and password:
        passwords.save(account.id, site.key, password)
        _add(account.saved_passwords, site.key)
    elif not email and old_email:
        passwords.delete(account.id, site.key)
        _discard(account.saved_passwords, site.key)

    if email != old_email:
        # We may be signed in as someone else
        site.session_file(account).unlink(missing_ok=True)
        if site is STORYGRAPH and old_email:
            history_file(account).unlink(missing_ok=True)
    if email != old_email or password:
        _discard(account.needs_sign_in, site.key)
    account.emails[site.key] = email


def forget_logins(account: Account) -> None:
    """Delete an account's passwords and sign it out."""
    for site in SITES:
        passwords.delete(account.id, site.key)
        site.session_file(account).unlink(missing_ok=True)
    account.saved_passwords = []


def forget_account(account: Account) -> None:
    """Delete everything we keep for an account."""
    forget_logins(account)
    history_file(account).unlink(missing_ok=True)


def _add(items: List[str], item: str) -> None:
    if item not in items:
        items.append(item)


def _discard(items: List[str], item: str) -> None:
    if item in items:
        items.remove(item)


def sign_in(
    account: Account,
    site: Site,
    confirmed: Event,
    cancelled: Event,
    on_download: Callable[[], None],
) -> bool:
    """
    Open a browser window and wait for the user to sign in to a site.

    For people who use two-factor codes or don't want to save a password, and for
    when a site wants to check that they're not a robot.

    Args:
        account: Whose session this will be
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
        saved = site.session_file(account)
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
    account: Account
    goodreads_csv: Optional[str] = None  # Use this export instead of downloading one
    first_sync: Optional[FirstSync] = None
    storygraph_csv: Optional[str] = None  # For FirstSync.COMPARE
    max_books: Optional[int] = None  # Stop after this many


def history_file(account: Account) -> Path:
    """Records which books have been copied."""
    return get_state_file(account.id)


def has_synced_before(account: Account) -> bool:
    return history_file(account).exists()


def run_sync(
    request: SyncRequest,
    on_stage: Callable[[str], None],
    on_progress: Callable[[int, int, str], None],
    should_stop: Callable[[], bool],
) -> SyncResult:
    """
    Bring one account's StoryGraph up to date with Goodreads.

    Args:
        request: What to sync and how
        on_stage: Called with a description of each step
        on_progress: Called with (position, total, title) before each book
        should_stop: Return True to stop at the next safe point

    Raises:
        SyncError: If the sync could not finish. Use explain() to describe it.
    """
    try:
        return _run_sync(request, on_stage, on_progress, should_stop)
    except (GoodreadsExportError, StoryGraphUploadError) as e:
        # Both clients say "Login ..." when they couldn't sign in with a password
        if str(e).startswith("Login") and not _is_interruption(e):
            site = GOODREADS if isinstance(e, GoodreadsExportError) else STORYGRAPH
            raise PasswordRejectedError(site.name) from e
        raise


def _run_sync(
    request: SyncRequest,
    on_stage: Callable[[str], None],
    on_progress: Callable[[int, int, str], None],
    should_stop: Callable[[], bool],
) -> SyncResult:
    setup_logging()
    if request.goodreads_csv:
        _check_export(request.goodreads_csv, "Book Id", "Goodreads")
    if request.storygraph_csv:
        _check_export(request.storygraph_csv, "ISBN/UID", "StoryGraph")

    account = request.account
    logins = AccountConfig(account.id, *(
        login
        for site in SITES
        for login in (account.emails.get(site.key, ""), _password(account, site))
    ))
    config = Config([logins], max_sync_items=request.max_books)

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
            client = GoodreadsClient(
                browser, logins.goodreads_email, logins.goodreads_password, account.id
            )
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
            if seed_state(csv_path, existing, account.id) != 0:
                raise SyncError("Could not work out which books are already on StoryGraph")

        return sync_csv(
            csv_path,
            logins,
            config,
            logger,
            get_browser=lambda: browser,
            on_progress=lambda i, total, book: on_progress(i, total, book.title),
            should_stop=should_stop,
        )


def _password(account: Account, site: Site) -> str:
    return passwords.load(account.id, site.key) if site.key in account.saved_passwords else ""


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

_WINDOW_CLOSED = "has been closed"
_OFFLINE_CODES = (
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_NETWORK_CHANGED",
    "ERR_NETWORK_IO_SUSPENDED",
    "ERR_CONNECTION_",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_TIMED_OUT",
)


def _is_interruption(error: BaseException) -> bool:
    """Whether something outside the sites got in the way."""
    return any(sign in str(error) for sign in (_WINDOW_CLOSED, *_OFFLINE_CODES))


def explain(error: BaseException) -> str:
    """Describe an error in words that help someone who isn't technical."""
    text = str(error)
    if isinstance(error, BadFileError):
        return text
    if isinstance(error, PasswordRejectedError):
        return (
            f"Couldn't sign in to {error.service} with the saved password. Click Sign In to do it "
            f"yourself, in case {error.service} wants a code. If your password has changed, click "
            "Edit to update it."
        )
    if isinstance(error, LoginRequiredError):
        return f"{error.service} has signed you out. Click Sign In, then sync again."
    if _WINDOW_CLOSED in text:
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
