"""Finds new versions on GitHub and installs them over this one."""

import hashlib
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

import requests

from sync.paths import data_root

from . import REPO_URL, __version__

logger = logging.getLogger("sync.desktop.updater")

LATEST_RELEASE = f"{REPO_URL.replace('https://github.com/', 'https://api.github.com/repos/')}/releases/latest"
DOWNLOADS = f"{REPO_URL}/releases/download/"

# Waits for this copy to close, then puts the new one in its place and opens it.
# Puts the old one back if macOS won't allow that.
MAC_SWAP = """
while kill -0 "$1" 2>/dev/null; do sleep 0.2; done
app=${2:?} new=${3:?}
rm -rf "$app.old"
if mv "$app" "$app.old" && mv "$new" "$app"; then
    rm -rf "$app.old"
    open "$app"
else
    [ -e "$app" ] || mv "$app.old" "$app"
    rm -rf "$new"
    open "$app" --args --update-failed
fi
"""


class UpdateError(Exception):
    """The update could not be installed. The message is shown to the user."""


@dataclass(frozen=True)
class Update:
    version: str
    url: str
    sha256: str


def can_update() -> bool:
    """Whether this is an installed copy, rather than running from source."""
    return getattr(sys, "frozen", False) and sys.platform in ("win32", "darwin")


def installer_name() -> str:
    """The release file for this computer. .github/workflows/desktop.yml names them."""
    if sys.platform == "win32":
        return "Goodreads-to-StoryGraph-Windows.exe"
    chip = "Apple-Silicon" if platform.machine() == "arm64" else "Intel"
    return f"Goodreads-to-StoryGraph-Mac-{chip}.dmg"


def find_update() -> Optional[Update]:
    """
    Look for a published release that is newer than this copy.

    Raises:
        requests.RequestException: If GitHub can't be reached
    """
    response = requests.get(
        LATEST_RELEASE, headers={"Accept": "application/vnd.github+json"}, timeout=20
    )
    if response.status_code == 404:
        return None  # Nothing has been released yet
    response.raise_for_status()
    release = response.json()

    newest = _parse_version(release["tag_name"])
    if newest is None or newest <= _parse_version(__version__):
        return None
    for asset in release["assets"]:
        if asset["name"] == installer_name():
            url, digest = asset["browser_download_url"], asset.get("digest") or ""
            if not url.lower().startswith(DOWNLOADS.lower()) or not digest.startswith("sha256:"):
                logger.warning(f"Ignoring {url}: unexpected address or no checksum")
                return None
            return Update(".".join(map(str, newest)), url, digest.removeprefix("sha256:"))
    logger.info(f"{release['tag_name']} has no {installer_name()}")
    return None


def _parse_version(text: str) -> Optional[Tuple[int, ...]]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else None


def download(update: Update, on_progress: Callable[[int], None]) -> Path:
    """
    Download an update and check that it arrived intact.

    Args:
        update: From find_update()
        on_progress: Called with the percentage done

    Raises:
        UpdateError: If the file isn't the one that was released
        requests.RequestException: If the download fails
    """
    folder = data_root() / "updates"
    shutil.rmtree(folder, ignore_errors=True)  # Earlier updates
    folder.mkdir(parents=True)
    path = folder / installer_name()
    checksum = hashlib.sha256()
    with requests.get(update.url, stream=True, timeout=60) as response:
        response.raise_for_status()
        size = int(response.headers.get("Content-Length") or 0)
        done = 0
        with open(path, "wb") as f:
            for chunk in response.iter_content(1024 * 256):
                f.write(chunk)
                checksum.update(chunk)
                done += len(chunk)
                if size:
                    on_progress(min(100, done * 100 // size))
    if checksum.hexdigest() != update.sha256:
        path.unlink()
        raise UpdateError("The update didn't download properly. Try again in a little while.")
    return path


def install(installer: Path) -> None:
    """
    Start replacing this copy of the app. The caller must then quit straight away.

    The new version opens by itself when it's in place.

    Raises:
        UpdateError: If this copy can't be replaced
    """
    logger.info(f"Installing {installer.name}")
    # Stops the new copy from thinking it is part of this one
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    if sys.platform == "win32":
        # Shows its progress but asks nothing. installer.iss opens the app after /UPDATE.
        subprocess.Popen(
            [str(installer), "/SILENT", "/NORESTART", "/UPDATE=1"],
            env=env,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        return

    app = Path(sys.executable).parents[2]  # Name.app/Contents/MacOS/Name
    new = _unpack_mac_app(installer, app)
    subprocess.Popen(
        ["/bin/sh", "-c", MAC_SWAP, "update", str(os.getpid()), str(app), str(new)],
        env=env,
        start_new_session=True,
    )


def _unpack_mac_app(disk_image: Path, app: Path) -> Path:
    """Copy the app out of a disk image, next to the installed one."""
    if str(app).startswith(("/Volumes/", "/private/var/folders/")):
        raise UpdateError(
            "Move the app to your Applications folder and open it from there, then update."
        )
    if not os.access(app.parent, os.W_OK):
        raise UpdateError(
            f"Your account isn't allowed to change the {app.parent.name} folder. "
            "Ask whoever looks after this Mac to update the app."
        )
    new = app.with_name(f".{app.stem} update.app")
    shutil.rmtree(new, ignore_errors=True)
    mount = tempfile.mkdtemp()
    try:
        _run("hdiutil", "attach", disk_image, "-mountpoint", mount, "-nobrowse", "-readonly")
        try:
            _run("ditto", Path(mount) / app.name, new)
        finally:
            _run("hdiutil", "detach", mount, "-force")
    except subprocess.CalledProcessError as e:
        logger.error(f"{e}: {e.stderr}")
        raise UpdateError("The update couldn't be unpacked. Try again in a little while.") from e
    return new


def _run(*command: object) -> None:
    subprocess.run([str(part) for part in command], check=True, capture_output=True, text=True)
