"""Finding a browser to work with, or downloading one."""

import logging
import os
import subprocess
import sys
from typing import Callable, Optional, Sequence

from playwright._impl._driver import compute_driver_executable, get_driver_env
from playwright.sync_api import Browser, Playwright
from playwright.sync_api import Error as BrowserError

from sync.browser import launch_browser
from sync.exceptions import SyncError
from sync.paths import data_root

logger = logging.getLogger("sync.desktop.browsers")

INSTALLED_BROWSERS = ("chrome", "msedge")


class NoBrowserError(SyncError):
    """No usable browser is installed and one could not be downloaded."""


def use_private_browser_folder() -> None:
    """Make Playwright keep any browser it downloads in the app's data folder.

    Must be called before Playwright starts.
    """
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str((data_root() / "browsers").resolve()))


def open_browser(
    playwright: Playwright,
    headless: bool,
    on_download: Optional[Callable[[], None]] = None,
    installed: Sequence[str] = INSTALLED_BROWSERS,
) -> Browser:
    """
    Open Chrome or Edge if installed, otherwise a private copy of Chromium.

    Args:
        playwright: Playwright instance
        headless: Whether to hide the browser window
        on_download: Called before downloading Chromium, which takes a while
        installed: Which installed browsers to try

    Raises:
        NoBrowserError: If there is no browser and downloading one failed
    """
    for channel in installed:
        try:
            return launch_browser(playwright, headless=headless, channel=channel)
        except BrowserError as e:
            logger.info(f"Can't use {channel}: {_first_line(e)}")

    try:
        return launch_browser(playwright, headless=headless)
    except BrowserError as e:
        logger.info(f"No downloaded browser yet: {_first_line(e)}")

    if on_download:
        on_download()
    _download_chromium()
    try:
        return launch_browser(playwright, headless=headless)
    except BrowserError as e:
        raise NoBrowserError(f"The downloaded browser would not start: {e}") from e


def _download_chromium() -> None:
    logger.info("Downloading Chromium")
    result = subprocess.run(
        [*compute_driver_executable(), "install", "chromium", "--no-shell"],
        env=get_driver_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if result.returncode != 0:
        raise NoBrowserError(f"Downloading a browser failed: {result.stdout[-2000:]}")


def _first_line(error: Exception) -> str:
    return str(error).strip().splitlines()[0]
