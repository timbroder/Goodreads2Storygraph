"""Where the app keeps its files, and the user's settings."""

import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import List, Optional

from sync.paths import artifacts_dir, data_root, logs_dir

from . import APP_NAME

DAY = 24 * 60 * 60
AUTO_SYNC_INTERVAL = DAY
RETRY_INTERVAL = 4 * 60 * 60
KEEP_FILES_FOR = 30 * DAY


def default_data_dir() -> Path:
    """The usual place for app data on this operating system."""
    home = Path.home()
    if sys.platform == "win32":
        return Path(os.getenv("LOCALAPPDATA") or home / "AppData" / "Local") / APP_NAME
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    return Path(os.getenv("XDG_DATA_HOME") or home / ".local" / "share") / APP_NAME


def prepare_data_dir() -> Path:
    """Create the data folder and point the sync package at it."""
    os.environ.setdefault("DATA_PATH", str(default_data_dir()))
    root = data_root()
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        root.chmod(0o700)  # Sign-in cookies are kept here
    return root


def remove_old_files(now: Optional[float] = None) -> None:
    """Delete exports, screenshots and per-sync logs that are over a month old."""
    cutoff = (now or time.time()) - KEEP_FILES_FOR
    for folder in (artifacts_dir(), logs_dir() / "runs"):
        for path in folder.rglob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass  # In use or already gone; it will go next time


@dataclass
class Settings:
    auto_sync: bool = False
    show_browser: bool = False
    last_attempt: float = 0
    last_success: float = 0
    signed_out: List[str] = field(default_factory=list)  # Sites that ended our session

    @staticmethod
    def _path() -> Path:
        return data_root() / "settings.json"

    @classmethod
    def load(cls) -> "Settings":
        try:
            data = json.loads(cls._path().read_text(encoding="utf-8"))
            known = {f.name for f in fields(cls)}
            return cls(**{k: v for k, v in data.items() if k in known})
        except (OSError, ValueError, AttributeError):
            return cls()

    def save(self) -> None:
        tmp = self._path().with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(self._path())

    def is_sync_due(self, now: float) -> bool:
        """Whether an automatic sync should start now."""
        return (
            self.auto_sync
            and now - self.last_success >= AUTO_SYNC_INTERVAL
            and now - self.last_attempt >= RETRY_INTERVAL
        )
