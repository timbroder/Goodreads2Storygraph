"""A stand-in for Goodreads and StoryGraph, served inside a real browser.

The pages have only what the sync's selectors look for, so these tests show that
the app works against sites shaped the way the selectors expect. They can't show
that the real sites still look like that.
"""

import csv
import io
from urllib.parse import parse_qs, urlparse

GOODREADS_COLUMNS = [
    "Book Id", "Title", "Author", "ISBN", "ISBN13", "My Rating",
    "Date Read", "Date Added", "Exclusive Shelf", "My Review",
]


def goodreads_csv(books) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, GOODREADS_COLUMNS)
    writer.writeheader()
    writer.writerows(books)
    return out.getvalue()


def book(id, title, shelf="read", **extra):
    return {
        "Book Id": id, "Title": title, "Author": "A. Writer", "ISBN13": f'="978000000{id:0>4}"',
        "My Rating": "0", "Date Added": "2024/01/01", "Exclusive Shelf": shelf, **extra,
    }


class FakeSites:
    def __init__(self, books):
        self.books = books
        self.missing_from_storygraph = set()  # Book Ids
        self.libraries = {}  # By who is signed in to StoryGraph: shelf by uuid
        self.button_text = str.capitalize  # How StoryGraph writes the names of shelves
        self.last_year = 2030  # The latest year that a read can be given
        self.add_read_button = "Add reread"  # As on the real site, for a book that's been read
        self.sign_in_automatically = True
        self.password = None  # Set to make sign-in pages ask for this password
        self.signed_out = set()  # Sites that ignore their session cookie
        self.offline = False
        self.browsers_opened_hidden = []  # For each browser, whether it was headless
        self.close_window_on = None  # Hostname whose window the user closes on arrival
        self.actions = []  # What was done on StoryGraph, in order
        self.used_by = []  # Who did each of them

    @property
    def shelves(self):
        """The library of someone who signed in without a password."""
        return self.libraries.setdefault("1", {})

    def serve(self, context):
        """Answer every request made from a browser context."""
        context.route("**/*", self._handle)
        return context

    def _handle(self, route):
        url = urlparse(route.request.url)
        if self.offline:
            return route.abort("internetdisconnected")
        page = {
            "www.goodreads.com": self._goodreads,
            "app.thestorygraph.com": self._storygraph,
        }.get(url.hostname)
        if page is None:
            return route.abort()
        if url.hostname == self.close_window_on and url.path == "/":
            script = "setTimeout(() => fetch('/close-window'), 300)"
            return route.fulfill(content_type="text/html", body=f"<script>{script}</script>")
        if url.path == "/close-window":
            return route.request.frame.page.close()  # As if the user had closed it
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        body = page(url.path, query, route.request.headers.get("cookie", ""))
        if isinstance(body, dict):
            return route.fulfill(**body)
        route.fulfill(content_type="text/html; charset=utf-8", body=f"<!doctype html><body>{body}")

    def _password_page(self, cookie, email_field, password_field):
        return f"""<input name="{email_field}"><input name="{password_field}" type="password">
            <button type="submit" onclick="go()">Sign in</button><script>
            function go() {{
                const [email, password] = [...document.querySelectorAll('input')].map(i => i.value);
                if (password !== {self.password!r}) return document.body.append('Wrong password');
                document.cookie = "{cookie}=" + email + "; path=/; max-age=9999"; location.href = "/";
            }}</script>"""

    def _sign_in_page(self, cookie):
        auto = "setTimeout(go, 300)" if self.sign_in_automatically else ""
        return f"""<h1>Sign in</h1><button onclick="go()">Sign in</button><script>
            function go() {{ document.cookie = "{cookie}=1; path=/; max-age=9999"; location.href = "/"; }}
            {auto}</script>"""

    # --- Goodreads --------------------------------------------------------------------

    def _goodreads(self, path, query, cookies):
        signed_in = "gr_session=" in cookies and "goodreads" not in self.signed_out
        if path == "/user/sign_in" and self.password:
            return '<a href="/ap/signin">Sign in with email</a>'
        if path == "/ap/signin":
            return self._password_page("gr_session", "email", "password")
        if path == "/user/sign_in":
            return self._sign_in_page("gr_session")
        if path == "/review/import" and signed_in:
            return """<button class="js-LibraryExport" onclick="
                document.querySelector('.fileList').innerHTML =
                    '<a href=&quot;/export/library.csv&quot;>Your export</a>'">Export Library</button>
                <div class="fileList"></div>"""
        if path == "/export/library.csv" and signed_in:
            return {
                "headers": {
                    "content-type": "text/csv; charset=utf-8",
                    "content-disposition": "attachment; filename=goodreads_library_export.csv",
                },
                "body": goodreads_csv(self.books),
            }
        return '<a href="/review/list">My Books</a>' if signed_in else "<h1>Meet your next book</h1>"

    # --- StoryGraph ---------------------------------------------------------------------

    @staticmethod
    def _is_found(book, search_term):
        """StoryGraph finds books by any words from the title and author, but not by a series number."""
        return set(search_term.lower().split()) <= set(f"{book['Title']} {book['Author']}".lower().split())

    @staticmethod
    def _search_result(book):
        """As on the real site, the series is above the title and isn't part of it."""
        title, _, series = book["Title"].partition(" (")
        return f"""<div class="book-pane" data-book-id="uuid-{book["Book Id"]}">
            <div class="book-title-author-and-series"><p><a>{series.rstrip(")").replace(",", "")}</a></p>
            <h3><a>{title}</a></h3><p><a>{book["Author"]}</a></p></div></div>"""

    def _storygraph(self, path, query, cookies):
        if path == "/users/sign_in" and self.password:
            return self._password_page("sg_session", "user[email]", "user[password]")
        if path == "/users/sign_in":
            return self._sign_in_page("sg_session")
        if "sg_session=" not in cookies or "storygraph" in self.signed_out:
            return "<h1>Welcome to The StoryGraph</h1>"
        nav = '<a href="/users/sign_out">Sign out</a>'
        user = cookies.split("sg_session=")[1].split(";")[0]
        library = self.libraries.setdefault(user, {})

        if path == "/did":
            self.actions.append(query)
            if "shelf" in query:
                library[query["book"]] = query["shelf"]
            self.used_by.append(user)
            return nav
        if path == "/browse":
            found = [
                b for b in self.books
                if b["Book Id"] not in self.missing_from_storygraph
                and (query["search_term"] in b["ISBN13"] or self._is_found(b, query["search_term"]))
            ]
            return nav + "".join(self._search_result(b) for b in found)
        if path.startswith("/books/"):
            uuid = path.split("/")[-1]
            def button(shelf):
                return (f'<button class="read-status-button" onclick="location.href=\'/did?book={uuid}'
                        f'&shelf={shelf}\'">{self.button_text(shelf)}</button>')

            current = library.get(uuid)
            others = [s for s in ("to read", "read", "currently reading", "did not finish") if s != current]
            if current:
                first = f'<button class="read-status-label">{self.button_text(current)}</button>'
            else:
                first = button(others.pop(0))
            options = "".join(button(shelf) for shelf in others)
            return f"""{nav}<div class="dropdown">
                {first}
                <button class="expand-dropdown-button"
                    onclick="document.getElementById('more').hidden=false">Expand dropdown menu</button>
                <div id="more" hidden>{options}</div></div>
                <a href="/reviews/new?book_id={uuid}">Add review</a>"""
        if path == "/read_instances/new":
            selects = "".join(
                f'<select name="new_read_instance[{part}]">'
                + "".join(f"<option>{n}</option>" for n in numbers) + "</select>"
                for part, numbers in (
                    ("day", range(1, 32)), ("month", range(1, 13)), ("year", range(2000, self.last_year + 1)),
                )
            )
            return f"""{nav}{selects}<input onclick="
                const [d, m, y] = [...document.querySelectorAll('select')].map(s => s.value);
                location.href = `/did?book={query["book_id"]}&finished=${{y}}-${{m}}-${{d}}`; return false" type="submit" value="{self.add_read_button}">"""
        if path == "/reviews/new":
            stars = "".join(f"<option>{n}</option>" for n in range(6))
            return f"""{nav}<select id="stars_integer">{stars}</select><div contenteditable=true>&nbsp;</div>
                <button onclick="location.href = `/did?book={query["book_id"]}`
                    + `&stars=${{document.querySelector('select').value}}`
                    + `&review=${{document.querySelector('[contenteditable]').innerText}}`">Add Review</button>"""
        return f"{nav}<p>Hi there, reader</p>"
