"""StoryGraph client for syncing individual books via browser automation."""

import logging
import random
import re
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Set
from urllib.parse import urlencode

from playwright.sync_api import Browser, Locator, Page

from .exceptions import (
    BookNotFoundError,
    BookSyncError,
    LoginRequiredError,
    StoryGraphUploadError,
)
from .models import BookRecord, is_same_title, main_title, plain_title
from .paths import artifacts_dir, state_dir
from .selectors import StoryGraphSelectors


logger = logging.getLogger("sync.storygraph")

# For things that are already on the page. Playwright would wait 30 seconds.
ACTION_TIMEOUT_MS = 5000


class StoryGraphClient:
    """Client for automating StoryGraph book operations."""

    def __init__(self, browser: Browser, email: str, password: str, account_name: str = "default"):
        self.browser = browser
        self.email = email
        self.password = password
        self.account_name = account_name
        self.page: Optional[Page] = None
        self._evidence_saved: Set[str] = set()
        self.storage_state_path = state_dir() / f"playwright_storage_storygraph_{account_name}.json"

    def login(self) -> None:
        """Login to StoryGraph using stored session or credentials."""
        try:
            if self.storage_state_path.exists():
                logger.info("Using stored StoryGraph session")
                context = self.browser.new_context(storage_state=str(self.storage_state_path))
                self.page = context.new_page()
                self.page.goto("https://app.thestorygraph.com/")
                self.page.wait_for_timeout(2000)

                if self._is_logged_in():
                    logger.info("Stored session is valid")
                    self._save_storage_state()  # Keep cookies the site just renewed
                    return

                if self.page.is_closed():
                    raise StoryGraphUploadError("The browser window has been closed")

                logger.info("Stored session expired")
                self._save_screenshot("session_expired")
                self.page.close()
                context.close()

            if not self.password:
                raise LoginRequiredError("StoryGraph")

            context = self.browser.new_context()
            self.page = context.new_page()

            logger.info("Navigating to StoryGraph login")
            self.page.goto(StoryGraphSelectors.LOGIN_URL)
            self.page.wait_for_load_state("networkidle")

            logger.info("Entering credentials")
            self.page.fill(StoryGraphSelectors.LOGIN_EMAIL_INPUT, self.email)
            self.page.fill(StoryGraphSelectors.LOGIN_PASSWORD_INPUT, self.password)

            self.page.click(StoryGraphSelectors.LOGIN_SUBMIT_BUTTON)
            self.page.wait_for_load_state("networkidle")
            # Wait for redirect after login — "Signing in..." can take a moment
            self.page.wait_for_timeout(3000)
            # Wait for the URL to change away from sign_in page
            try:
                self.page.wait_for_url("**/sign_in**", timeout=1000)
            except Exception:
                pass  # Good — URL changed, meaning we redirected away from login
            self.page.wait_for_load_state("networkidle")

            if not self._is_logged_in():
                self._save_screenshot("login_failed")
                raise StoryGraphUploadError("Login verification failed")

            logger.info("Login successful")
            self._save_storage_state()

        except (LoginRequiredError, StoryGraphUploadError):
            raise
        except Exception as e:
            self._save_screenshot("login_error")
            raise StoryGraphUploadError(f"Login failed: {e}")

    def upload_csv(self, csv_path: str) -> None:
        """Upload CSV file to StoryGraph (deprecated — use add_book instead)."""
        warnings.warn(
            "upload_csv is deprecated. StoryGraph CSV import is broken. Use add_book() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        if not self.page:
            raise StoryGraphUploadError("Not logged in")

        try:
            self.page.goto(StoryGraphSelectors.IMPORT_URL)
            self.page.wait_for_load_state("networkidle")

            file_input = self.page.locator(StoryGraphSelectors.FILE_INPUT)
            file_input.set_input_files(csv_path)

            # Find and click the submit/import button
            logger.info("Looking for submit button")
            submit_button = self.page.locator('input[type="submit"], button[type="submit"], button:has-text("Import"), button:has-text("Submit")')
            if submit_button.count() > 0:
                logger.info("Clicking submit button")
                self._save_screenshot("before_submit")
                submit_button.first.click()

                # Wait for the page to process - button may show "Submitting..."
                self.page.wait_for_timeout(3000)
                self._save_screenshot("after_submit")

                # StoryGraph import is asynchronous - it queues the import
                # Check for either success message or "submitted" confirmation
                logger.info("Waiting for submission confirmation")
                try:
                    # Wait for any indication that submission was accepted
                    self.page.wait_for_selector(
                        ':text("queued"), :text("submitted"), :text("will receive an email"), :text("processing"), .alert-success, .notice',
                        timeout=30000
                    )
                    logger.info("Import submitted successfully (processing asynchronously)")
                except Exception:
                    # If no specific message, check if the button changed state
                    logger.info("No explicit confirmation, checking page state")
                    self._save_screenshot("submission_state")
            else:
                logger.warning("No submit button found")

            self._save_screenshot("upload_complete")

        except Exception as e:
            self._save_screenshot("upload_failed")
            self._save_html("upload_failed")
            raise StoryGraphUploadError(f"Upload failed: {e}")

    def find_book(self, book: BookRecord) -> Optional[str]:
        """
        Search for a book on StoryGraph and return its UUID.

        Tries ISBN search first, falls back to title+author.

        Returns:
            StoryGraph book UUID, or None if not found.
        """
        if not self.page:
            raise StoryGraphUploadError("Not logged in")

        # Try ISBN search first
        isbn = book.search_isbn()
        if isbn:
            uuid = self._search_for_book(isbn)
            if uuid:
                return uuid
            logger.debug(f"ISBN search returned no results for '{book.title}', trying title+author")

        # Fall back to title + author, then leave out the subtitle as well
        for title in dict.fromkeys([plain_title(book.title), main_title(book.title)]):
            uuid = self._search_for_book(f"{title} {book.author}", book.title)
            if uuid:
                return uuid

        return None

    def _search_for_book(self, search_term: str, title: Optional[str] = None) -> Optional[str]:
        """
        Execute a search on StoryGraph and return the UUID of the best result.

        Args:
            search_term: What to search for
            title: The book's title, to skip results for other books by the same
                author. Leave out when searching by ISBN, which finds just the one book.
        """
        url = f"{StoryGraphSelectors.BROWSE_URL}?{urlencode({'search_term': search_term})}"
        self.page.goto(url)
        self.page.wait_for_load_state("networkidle")
        self.page.wait_for_timeout(1000)  # Extra wait for Turbo rendering

        book_panes = self.page.locator(StoryGraphSelectors.SEARCH_RESULTS_BOOK_PANE)
        if book_panes.count() == 0:
            return None

        best = book_panes.first
        if title:
            best = next((p for p in book_panes.all() if self._shows_title(p, title)), None)
            if best is None:
                logger.info(f"None of the {book_panes.count()} results for '{search_term}' has the right title")
                return None
        return best.get_attribute(StoryGraphSelectors.BOOK_PANE_DATA_ID)

    def _shows_title(self, pane: Locator, title: str) -> bool:
        """Check for a title in a search result. The series and author are on other lines."""
        lines = pane.inner_text(timeout=ACTION_TIMEOUT_MS).splitlines()
        return any(is_same_title(title, line) for line in lines if line.strip())

    def add_book(self, book: BookRecord, send_date: bool = True) -> bool:
        """
        Add or update a single book on StoryGraph with full metadata.

        Args:
            book: BookRecord with the book's metadata
            send_date: Whether to add the read date. StoryGraph keeps a list of reads,
                so sending the same date again adds a second one.

        Returns:
            True if the read date was added

        Raises:
            BookNotFoundError: If book cannot be found on StoryGraph
            BookSyncError: If metadata operations fail
        """
        if not self.page:
            raise StoryGraphUploadError("Not logged in")

        logger.info(f"Syncing: {book.title} by {book.author}")

        # Step 1: Find the book
        uuid = self.find_book(book)
        if not uuid:
            raise BookNotFoundError(
                f"Could not find '{book.title}' by {book.author} on StoryGraph"
            )
        logger.debug(f"Found book UUID: {uuid}")

        try:
            # Step 2: Set shelf (this also adds the book to library if not already there)
            self._set_shelf(uuid, book.storygraph_shelf())

            # Step 3: Set rating (if non-zero)
            if book.my_rating > 0:
                # With a review as well, _set_review submits both together
                self._set_rating(uuid, book.my_rating, submit=not book.my_review)

            # Step 4: Set review (if non-empty)
            if book.my_review:
                self._set_review(uuid, book.my_review, book.my_rating)

            # Step 5: Add read date (if available and shelf is "read"). This comes last
            # because a book that fails is tried again, which would add the date twice.
            date_added = False
            if send_date and book.date_read and book.exclusive_shelf == "read":
                date_added = self._set_dates(uuid, book.date_read)

            logger.info(f"Successfully synced: {book.title}")
            return date_added

        except BookSyncError:
            raise
        except Exception as e:
            self._save_screenshot(f"sync_failed_{uuid[:8]}")
            raise BookSyncError(f"Failed to sync '{book.title}': {e}")

    def _set_shelf(self, uuid: str, shelf: str) -> None:
        """Navigate to book page and set the shelf.

        StoryGraph DOM structure for shelf controls:
        - Status button: button.read-status-label (text = current shelf name)
        - Chevron: button:has-text("Expand dropdown menu") inside div.dropdown
        - Dropdown options: button:text-is("read"), button:text-is("to read"), etc.
        - For books not in library: button "Add to your To-Read Pile" with similar dropdown
        """
        book_url = f"{StoryGraphSelectors.BOOK_PAGE_URL}/{uuid}"
        self.page.goto(book_url)
        self.page.wait_for_load_state("networkidle")
        self.page.wait_for_timeout(1000)

        target = shelf  # "read", "to read", "currently reading", "did not finish"

        # Check if already on the correct shelf via the status label button
        status_btn = self.page.locator("button.read-status-label").first
        try:
            if status_btn.count() > 0:
                current_shelf = status_btn.text_content().strip().lower()
                if current_shelf == target:
                    logger.debug(f"Book already on shelf: {shelf}")
                    return
        except Exception:
            pass

        # Case 1: Book is already in library (has status label + dropdown)
        if status_btn.count() > 0:
            try:
                # Shortcut: "Mark as finished" for read shelf
                if shelf == "read":
                    finished_btn = self.page.locator(
                        'button:has-text("Mark as finished"):visible, button.mark-as-finished-btn:visible'
                    ).first
                    if finished_btn.count() > 0:
                        finished_btn.click()
                        self.page.wait_for_timeout(1500)
                        logger.debug("Marked as finished (read)")
                        return

                if self._choose_from_shelf_menu(shelf):
                    return
            except Exception as e:
                logger.warning(f"Could not change the shelf: {e}")

        # Case 2: Book is NOT in library yet
        # The main button is button.read-status-button with text "to read"
        # (no button.read-status-label exists for non-library books)
        add_button = self.page.locator('button.read-status-button:visible').first
        try:
            if status_btn.count() == 0 and add_button.count() > 0:
                if shelf == "to read":
                    add_button.click()
                    self.page.wait_for_timeout(1500)
                    logger.debug("Added to To-Read")
                    return
                elif self._choose_from_shelf_menu(shelf):
                    return
        except Exception as e:
            logger.warning(f"Could not add to the library: {e}")

        self._save_evidence("shelf_not_set")
        raise BookSyncError(f"Could not set shelf to '{shelf}' for book {uuid}")

    def _choose_from_shelf_menu(self, shelf: str) -> bool:
        """Open the menu next to a book's shelf and choose another. Returns False if it isn't there."""
        menu = self.page.locator("div.dropdown button.expand-dropdown-button:visible").first
        if menu.count() == 0:
            return False
        menu.click(timeout=ACTION_TIMEOUT_MS)
        self.page.wait_for_timeout(500)

        # Capitals and wording vary. Match the whole label, because "read" is also
        # part of "to read" and "currently reading".
        label = re.compile(rf"^\s*(mark (book )?as )?{re.escape(shelf)}\s*$", re.IGNORECASE)
        for buttons in ("button.read-status-button:visible", "button:visible"):
            option = self.page.locator(buttons).filter(has_text=label).first
            if option.count() > 0:
                option.click(timeout=ACTION_TIMEOUT_MS)
                self.page.wait_for_timeout(1500)
                logger.debug(f"Set shelf to: {shelf}")
                return True
        return False

    def _navigate_to_review_page(self, uuid: str) -> bool:
        """Navigate to the review page for a book.

        First goes to the book page, then clicks the review link.
        Direct URL navigation to /reviews/new can redirect back to the
        book page in some cases.

        Returns True if successfully on the review page.
        """
        book_url = f"{StoryGraphSelectors.BOOK_PAGE_URL}/{uuid}"
        self.page.goto(book_url)
        self.page.wait_for_load_state("networkidle")
        self.page.wait_for_timeout(1000)

        # Find the review link by href pattern (the link text may be empty
        # or in a child element, so text matching is unreliable)
        review_link = self.page.locator(f'a[href*="reviews/new?book_id={uuid}"], a[href*="reviews/"][href*="{uuid}"]').first
        try:
            if review_link.count() > 0:
                review_link.click()
                self.page.wait_for_load_state("networkidle")
                self.page.wait_for_timeout(1000)
                # Check we're on the add/edit review form, not the community reviews page
                if "reviews/new" in self.page.url or "reviews/edit" in self.page.url:
                    return True
                if "book_reviews/" in self.page.url:
                    logger.debug("Redirected to community reviews — review already exists")
                    return False
        except Exception as e:
            logger.debug(f"Could not click review link: {e}")

        # Fallback: try direct URL with return_to
        review_url = f"{StoryGraphSelectors.REVIEW_URL}?book_id={uuid}&return_to=%2Fbooks%2F{uuid}"
        self.page.goto(review_url)
        self.page.wait_for_load_state("networkidle")
        self.page.wait_for_timeout(1000)
        if "book_reviews/" in self.page.url:
            logger.debug("Redirected to community reviews — review already exists")
            return False
        return "reviews/" in self.page.url

    def _set_rating(self, uuid: str, rating: int, submit: bool = True) -> None:
        """Navigate to review page and set star rating, submitting it unless told not to.

        If a review already exists (StoryGraph redirects to /book_reviews/),
        skip — don't overwrite existing ratings.
        """
        if rating < 1 or rating > 5:
            return

        if not self._navigate_to_review_page(uuid):
            logger.debug(f"Review/rating already exists for {uuid}, skipping")
            return

        try:
            int_select = self.page.locator(StoryGraphSelectors.RATING_INTEGER_SELECT)
            if int_select.count() > 0:
                int_select.select_option(str(rating))
                logger.debug(f"Set rating to {rating}")
                if submit:
                    self._submit_review()
            else:
                logger.debug(f"Rating select not found — review may already exist")
        except Exception as e:
            logger.warning(f"Could not set rating: {e}")

    def _set_review(self, uuid: str, review_text: str, rating: int = 0) -> None:
        """Set review text on the review page. Navigates to review page if not already there."""
        if not review_text:
            return

        # Navigate to review page if we're not already there
        if "reviews/" not in self.page.url or "book_reviews/" in self.page.url:
            if not self._navigate_to_review_page(uuid):
                logger.warning(f"Could not reach review page for {uuid}")
                return

            # Re-set rating if we navigated away
            if rating > 0:
                try:
                    self.page.locator(StoryGraphSelectors.RATING_INTEGER_SELECT).select_option(str(rating))
                except Exception:
                    pass

        try:
            # Find the contenteditable editor
            editor = self.page.locator(StoryGraphSelectors.REVIEW_EDITOR).first
            if editor.count() > 0:
                editor.click()
                editor.fill(review_text)
                logger.debug("Set review text")
            else:
                logger.warning("Review editor not found")
                return

            self._submit_review()
        except Exception as e:
            logger.warning(f"Could not set review: {e}")

    def _submit_review(self) -> None:
        """Submit the review form, which holds both the rating and the review text."""
        submit = self.page.locator(StoryGraphSelectors.REVIEW_SUBMIT).first
        if submit.count() > 0:
            submit.click()
            self.page.wait_for_timeout(2000)
            logger.debug("Submitted review")
        else:
            logger.warning("Review submit button not found")

    def _set_dates(self, uuid: str, date_read: str) -> bool:
        """Navigate to read history page and add a read with this finish date.

        Does nothing if that would be a reread. Marking a book as read already counts
        as one, so adding the date this way made StoryGraph list the book twice.

        Returns True if the date was submitted.
        """
        if not date_read:
            return False

        # Parse the date (Goodreads format: YYYY/MM/DD or YYYY-MM-DD)
        try:
            date_read_clean = date_read.replace("/", "-").strip()
            parts = date_read_clean.split("-")
            if len(parts) != 3:
                logger.warning(f"Cannot parse date: {date_read}")
                return False
            year, month, day = parts[0], str(int(parts[1])), str(int(parts[2]))
        except (ValueError, IndexError):
            logger.warning(f"Cannot parse date: {date_read}")
            return False

        history_url = f"{StoryGraphSelectors.READ_INSTANCES_URL}?book_id={uuid}"
        self.page.goto(history_url)
        self.page.wait_for_load_state("networkidle")
        self.page.wait_for_timeout(500)

        try:
            # Set finish date fields
            finish_day = self.page.locator(StoryGraphSelectors.READ_FINISH_DAY)
            finish_month = self.page.locator(StoryGraphSelectors.READ_FINISH_MONTH)
            finish_year = self.page.locator(StoryGraphSelectors.READ_FINISH_YEAR)

            submit = self.page.locator(StoryGraphSelectors.READ_HISTORY_SUBMIT).first
            if submit.count() > 0:
                label = submit.get_attribute("value") or submit.inner_text()
                if "reread" in label.lower():
                    logger.info(f"Did not send the read date {date_read}, because it would add a second read")
                    return False

            if finish_day.count() > 0:
                finish_day.select_option(day, timeout=ACTION_TIMEOUT_MS)
                finish_month.select_option(month, timeout=ACTION_TIMEOUT_MS)
                finish_year.select_option(year, timeout=ACTION_TIMEOUT_MS)
                logger.debug(f"Set finish date: {year}-{month}-{day}")

                # Submit the form
                if submit.count() > 0 and submit.is_visible():
                    submit.click()
                    self.page.wait_for_timeout(1000)
                    logger.debug("Submitted read history")
                    return True
                logger.warning("Read history submit button not found")
            else:
                logger.warning("Read history date fields not found")
        except Exception as e:
            logger.warning(f"Could not set read dates: {e}")
        self._save_evidence("date_not_set")
        return False

    def wait_with_jitter(
        self,
        delay_min: float = 3.0,
        delay_max: float = 8.0,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> None:
        """Wait a random amount of time to avoid rate limiting.

        Returns early if should_stop starts returning True.
        """
        delay = random.uniform(delay_min, delay_max)
        logger.debug(f"Waiting {delay:.1f}s before next operation")
        deadline = time.monotonic() + delay
        while (remaining := deadline - time.monotonic()) > 0:
            if should_stop and should_stop():
                return
            time.sleep(min(remaining, 0.25))

    def close(self) -> None:
        """Close browser context and page."""
        if self.page:
            try:
                self.page.context.close()
            except Exception as e:
                logger.warning(f"Error closing page: {e}")

    def _is_logged_in(self) -> bool:
        """Check if currently logged in."""
        try:
            # First check: are we NOT on the sign-in page?
            if "sign_in" in self.page.url:
                return False

            # Try selector-based detection with longer timeout
            self.page.wait_for_selector(
                StoryGraphSelectors.LOGGED_IN_INDICATOR,
                timeout=10000
            )
            return True
        except Exception:
            # Fallback: check if page contains a greeting or profile nav
            try:
                content = self.page.content()
                if "Hi there," in content or "Hello," in content:
                    return True
                # Check for nav links that only appear when logged in
                if "/users/sign_out" in content:
                    return True
            except Exception:
                pass
            return False

    def _save_storage_state(self) -> None:
        """Save browser storage state for session reuse."""
        try:
            self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
            self.page.context.storage_state(path=str(self.storage_state_path))
            logger.debug("Storage state saved")
        except Exception as e:
            logger.warning(f"Failed to save storage state: {e}")

    def _save_evidence(self, name: str) -> None:
        """Keep a copy of the page the first time something goes wrong in a sync."""
        if name not in self._evidence_saved:
            self._evidence_saved.add(name)
            self._save_screenshot(name)
            self._save_html(name)

    def _save_screenshot(self, name: str) -> None:
        """Save screenshot for debugging."""
        if not self.page:
            return
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            screenshot_dir = artifacts_dir() / "screenshots" / timestamp
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            screenshot_path = screenshot_dir / f"{name}.png"
            self.page.screenshot(path=str(screenshot_path))
            logger.info(f"Screenshot saved: {screenshot_path}")
        except Exception as e:
            logger.warning(f"Failed to save screenshot: {e}")

    def _save_html(self, name: str) -> None:
        """Save page HTML for debugging."""
        if not self.page:
            return
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            html_dir = artifacts_dir() / "html" / timestamp
            html_dir.mkdir(parents=True, exist_ok=True)
            html_path = html_dir / f"{name}.html"
            html_path.write_text(self.page.content(), encoding="utf-8")
            logger.info(f"HTML saved: {html_path}")
        except Exception as e:
            logger.warning(f"Failed to save HTML: {e}")
