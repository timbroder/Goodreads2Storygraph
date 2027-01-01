"""Custom exception classes for the sync package."""


class SyncError(Exception):
    """Base exception for all sync-related errors."""
    pass


class GoodreadsExportError(SyncError):
    """Failed to export or download Goodreads library."""
    pass


class StoryGraphUploadError(SyncError):
    """Failed to upload or verify upload to StoryGraph."""
    pass


class LoginRequiredError(SyncError):
    """The saved session is gone or expired and there is no password to log in with."""

    def __init__(self, service: str):
        super().__init__(f"{service} needs you to sign in again")
        self.service = service


class StateError(SyncError):
    """State file corruption or access issues."""
    pass


class PlaywrightError(SyncError):
    """Browser automation failures."""
    pass


class BookNotFoundError(StoryGraphUploadError):
    """Book could not be found on StoryGraph via ISBN or title+author search."""
    pass


class BookSyncError(StoryGraphUploadError):
    """Failed to set metadata (shelf, rating, dates, review) for a book."""
    pass
