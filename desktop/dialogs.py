"""The app's smaller windows."""

from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from sync.models import BookRecord

from .passwords import STORE_NAME
from .service import SITES, FirstSync, Site
from .storage import Account


class LoginFields:
    """The email and password for one site."""

    def __init__(self, site: Site, account: Optional[Account], on_change: Callable[[], None]):
        self.site = site
        self._old_email = account.emails.get(site.key, "") if account else ""
        self._has_saved = bool(account and site.key in account.saved_passwords)

        self.email = QLineEdit(self._old_email)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.box = QGroupBox(site.name)
        form = QFormLayout(self.box)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow("Email", self.email)
        form.addRow("Password", self.password)
        self.email.textChanged.connect(on_change)
        self.password.textChanged.connect(on_change)
        self.refresh()

    @property
    def values(self) -> Tuple[str, str]:
        return self.email.text().strip(), self.password.text()

    @property
    def _keeps_saved(self) -> bool:
        return self._has_saved and self.values[0] == self._old_email

    @property
    def complete(self) -> bool:
        """Both filled in, or both empty for someone who'd rather sign in by hand."""
        email, password = self.values
        return bool(email) == bool(password) or self._keeps_saved

    def refresh(self) -> None:
        self.password.setPlaceholderText("Saved. Type here to change it." if self._keeps_saved else "")


class AccountDialog(QDialog):
    """Adds or changes an account."""

    def __init__(self, parent: QWidget, account: Optional[Account], other_names: List[str]):
        super().__init__(parent)
        self.setWindowTitle(f"Edit {account.name}" if account else "Add an account")
        self.remove_requested = False
        self._other_names = {name.casefold() for name in other_names}

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.name = QLineEdit(account.name if account else "")
        self.name.setPlaceholderText("Whose books are these?")
        self.name.textChanged.connect(self._refresh)
        form.addRow("Name", self.name)
        layout.addLayout(form)

        self.logins: Dict[str, LoginFields] = {}
        for site in SITES:
            fields = LoginFields(site, account, self._refresh)
            self.logins[site.key] = fields
            layout.addWidget(fields.box)

        note = QLabel(
            f"Passwords are saved in {STORE_NAME}, and only used to sign in to that site.\n\n"
            "If you use two-factor codes, or sign in with Apple, leave the email and password "
            "empty. You can sign in through a browser window instead."
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.save_button = buttons.addButton("Save", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        if account:
            remove = buttons.addButton("Remove Account…", QDialogButtonBox.ButtonRole.DestructiveRole)
            remove.clicked.connect(self._remove)
        layout.addWidget(buttons)
        self.setMinimumWidth(460)
        self._refresh()

    def _refresh(self) -> None:
        if not hasattr(self, "save_button"):
            return  # Still being built
        name = self.name.text().strip()
        for fields in self.logins.values():
            fields.refresh()
        self.save_button.setEnabled(
            bool(name)
            and name.casefold() not in self._other_names
            and all(fields.complete for fields in self.logins.values())
        )

    def _remove(self) -> None:
        answer = QMessageBox.question(
            self,
            "Remove this account?",
            "This forgets its passwords and which books have been copied. "
            "Nothing changes on Goodreads or StoryGraph.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Ok:
            self.remove_requested = True
            self.reject()


class FirstSyncDialog(QDialog):
    """Asks what's already on StoryGraph, so books aren't copied twice."""

    def __init__(self, parent: QWidget, account: Account):
        super().__init__(parent)
        self.setWindowTitle(f"Before the first sync for {account.name}")
        self.storygraph_csv: Optional[str] = None

        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        question = QLabel("<b>Which books are already in this StoryGraph library?</b>")
        layout.addWidget(question)

        self._options: Dict[FirstSync, QRadioButton] = {}
        self._add_option(
            layout, FirstSync.COPY_ALL, "None of them",
            "Copies everything. Allow around half a minute per book; you can stop and "
            "carry on whenever you like.",
        )
        self._add_option(
            layout, FirstSync.ONLY_NEW, "All of them",
            "Leaves what's there alone and only copies changes you make on Goodreads from now on.",
        )
        self._add_option(
            layout, FirstSync.COMPARE, "Some of them",
            "Copies the missing books, and moves any that are further along on Goodreads, such as "
            "ones you've finished. To find them, the app needs its StoryGraph export: "
            '<a href="https://app.thestorygraph.com/user-export">get it from StoryGraph</a>, '
            "then choose the file here.",
        )

        self._file_button = QPushButton("Choose StoryGraph Export…")
        self._file_button.clicked.connect(self._choose_file)
        file_row = QHBoxLayout()
        file_row.setContentsMargins(24, 0, 0, 0)
        file_row.addWidget(self._file_button)
        self._file_name = QLabel()
        file_row.addWidget(self._file_name, 1)
        layout.addLayout(file_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._start = buttons.addButton("Start Sync", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addSpacing(8)
        layout.addWidget(buttons)
        self.setMinimumWidth(500)
        self._refresh()

    @property
    def choice(self) -> Optional[FirstSync]:
        return next((c for c, button in self._options.items() if button.isChecked()), None)

    def _add_option(self, layout: QVBoxLayout, choice: FirstSync, label: str, hint: str) -> None:
        button = QRadioButton(label)
        button.toggled.connect(self._refresh)
        self._options[choice] = button
        description = QLabel(hint)
        description.setWordWrap(True)
        description.setIndent(24)
        description.setOpenExternalLinks(True)
        layout.addSpacing(6)
        layout.addWidget(button)
        layout.addWidget(description)

    def _choose_file(self) -> None:
        path = choose_csv(self, "Choose your StoryGraph export")
        if path:
            self.storygraph_csv = path
            self._file_name.setText(Path(path).name)
            self._refresh()

    def _refresh(self) -> None:
        if not hasattr(self, "_start"):
            return  # Still being built
        comparing = self.choice is FirstSync.COMPARE
        self._file_button.setEnabled(comparing)
        self._start.setEnabled(
            self.choice is not None and (not comparing or self.storygraph_csv is not None)
        )


class FailedBooksDialog(QDialog):
    def __init__(self, parent: QWidget, failed: List[Tuple[BookRecord, str]]):
        super().__init__(parent)
        self.setWindowTitle("Books that weren't copied")
        layout = QVBoxLayout(self)
        intro = QLabel(
            "You can add these to StoryGraph yourself. The app will also try them again the "
            "next few times you sync."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        books = QListWidget()
        for book, reason in failed:
            why = "couldn't find it on StoryGraph" if reason == "not found" else "StoryGraph had a problem"
            books.addItem(f"{book.title} by {book.author} ({why})")
        layout.addWidget(books)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(520, 360)


def choose_csv(parent: QWidget, title: str) -> str:
    downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    path, _ = QFileDialog.getOpenFileName(parent, title, downloads, "Export files (*.csv)")
    return path
