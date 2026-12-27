"""Keeps passwords in the Mac's Keychain or in Windows Credential Manager."""

import logging
import sys

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

from . import APP_NAME

logger = logging.getLogger("sync.desktop")

STORE_NAME = {"darwin": "your Mac's Keychain", "win32": "Windows Credential Manager"}.get(
    sys.platform, "your computer's password store"
)


def use_system_store() -> None:
    """Choose the store by name, because a packaged app can't discover it."""
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring

        keyring.set_keyring(Keyring())
    elif sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        keyring.set_keyring(WinVaultKeyring())


def _entry(account_id: str, site_key: str) -> str:
    return f"{account_id}/{site_key}"


def save(account_id: str, site_key: str, password: str) -> None:
    """Raises KeyringError if the password can't be saved."""
    keyring.set_password(APP_NAME, _entry(account_id, site_key), password)


def load(account_id: str, site_key: str) -> str:
    """Return the saved password, or nothing if there isn't one or we aren't allowed it."""
    try:
        return keyring.get_password(APP_NAME, _entry(account_id, site_key)) or ""
    except KeyringError as e:
        logger.warning(f"Could not read a saved password: {e}")
        return ""


def delete(account_id: str, site_key: str) -> None:
    try:
        keyring.delete_password(APP_NAME, _entry(account_id, site_key))
    except PasswordDeleteError:
        pass  # There wasn't one
    except KeyringError as e:
        logger.warning(f"Could not delete a saved password: {e}")
