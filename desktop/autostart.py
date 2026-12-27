"""Opening the app when the user logs in, so automatic syncs keep happening."""

import plistlib
import sys
from pathlib import Path

from . import APP_ID

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "GoodreadsToStoryGraph"  # Also removed by packaging/windows/installer.iss


class AutostartError(Exception):
    """Opening at login could not be set up. The message is shown to the user."""


def set_autostart(enabled: bool) -> None:
    """Turn opening at login on or off. Does nothing when run from source."""
    if not getattr(sys, "frozen", False):
        return
    if sys.platform == "win32":
        _set_windows(enabled, sys.executable)
    elif sys.platform == "darwin":
        if enabled and sys.executable.startswith(("/Volumes/", "/private/var/folders/")):
            # Running from the disk image, or from a temporary copy macOS made
            raise AutostartError(
                "Move the app to your Applications folder and open it from there, "
                "then turn on automatic syncing."
            )
        _set_mac(enabled, sys.executable)


def _set_windows(enabled: bool, executable: str) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, f'"{executable}" --background')
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def _set_mac(enabled: bool, executable: str) -> None:
    agent = Path.home() / "Library" / "LaunchAgents" / f"{APP_ID}.plist"
    if not enabled:
        agent.unlink(missing_ok=True)
        return
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_bytes(plistlib.dumps({
        "Label": APP_ID,
        "ProgramArguments": [executable, "--background"],
        "RunAtLoad": True,
        "ProcessType": "Interactive",
    }))
