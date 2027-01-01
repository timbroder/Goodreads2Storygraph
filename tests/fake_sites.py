"""A stand-in for Goodreads and StoryGraph, served inside a real browser.

The pages have only what the sync's selectors look for, so these tests show that
the app works against sites shaped the way the selectors expect. They can't show
that the real sites still look like that.
"""

import csv
import io
import itertools
from datetime import date
from urllib.parse import parse_qs, urlparse

GOODREADS_COLUMNS = [
    "Book Id", "Title", "Author", "ISBN", "ISBN13", "My Rating",
    "Date Read", "Date Added", "Exclusive Shelf", "My Review", "Read Count",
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
        self.shelf_forms = True  # Whether each shelf in the menu is a form, as on the real site
        self.histories = {}  # By who is signed in: for each book, its reads as [id, start, finish]
        self.dates_work = True  # Whether changes to reads are saved
        self.sign_in_automatically = True
        self.password = None  # Set to make sign-in pages ask for this password
        self.signed_out = set()  # Sites that ignore their session cookie
        self.offline = False
        self.browsers_opened_hidden = []  # For each browser, whether it was headless
        self.close_window_on = None  # Hostname whose window the user closes on arrival
        self.actions = []  # What was done on StoryGraph, in order
        self.used_by = []  # Who did each of them
        self._read_ids = itertools.count(1001)

    @property
    def shelves(self):
        """The library of someone who signed in without a password."""
        return self.libraries.setdefault("1", {})

    @property
    def reads(self):
        """The dates of every read, for someone who signed in without a password."""
        return {
            uuid: [f"{start}-{finish}" if start else finish for _, start, finish in reads]
            for uuid, reads in self.histories.get("1", {}).items() if reads
        }

    def add_read(self, uuid, start="", finish="", user="1"):
        reads = self.histories.setdefault(user, {}).setdefault(uuid, [])
        reads.append([str(next(self._read_ids)), start, finish])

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
        for name, values in parse_qs(route.request.post_data or "", keep_blank_values=True).items():
            query[name] = values[0]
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

    def _move(self, user, uuid, shelf):
        """StoryGraph makes up dates for a read when a book changes shelf."""
        today = date.today().strftime("%Y/%m/%d")
        reads = self.histories.setdefault(user, {}).setdefault(uuid, [])
        reading = next((read for read in reads if read[1] and not read[2]), None)
        if shelf == "currently reading":
            self.add_read(uuid, start=today, user=user)
        elif shelf == "read" and reading:
            reading[2] = today
        elif shelf == "read":
            self.add_read(uuid, finish=today, user=user)
        self.libraries[user][uuid] = shelf

    def _read_history(self, user, path, query):
        reads = self.histories.setdefault(user, {}).setdefault(query["book_id"], [])

        def form(name, id, action, button, start="", finish=""):
            chosen = [*(start or "//").split("/"), *(finish or "//").split("/")]
            parts = ["start_year", "start_month", "start_day", "year", "month", "day"]
            fields = "".join(
                f'<select name="{name}[{part}]"><option value=""></option>' + "".join(
                    f'<option value="{n}"{" selected" if value and int(value) == n else ""}>{n}</option>'
                    for n in (range(1950, 2100) if "year" in part else range(1, 32))
                ) + "</select>" for part, value in zip(parts, chosen)
            )
            return (f'<form id="{id}" action="{action}" method="post"><input type="hidden" name="authenticity_token"'
                    f' value="token">{fields}<input type="hidden" name="book_id" value="{query["book_id"]}">'
                    f'<input type="submit" name="commit" value="{button}"></form>')

        def sent(name, prefix=""):
            year, month, day = (query[f"{name}[{prefix}{part}]"] for part in ("year", "month", "day"))
            return f"{year}/{int(month):02}/{int(day):02}" if year else ""

        def shown(day):
            return f"{int(day[-2:])} {date(*map(int, day.split('/'))):%B %Y}" if day else ""

        if "authenticity_token" in query:
            assert query["authenticity_token"] == "token"
            if not self.dates_work:
                return "Something went wrong"
            id = query.get("read_instance_id") or path.split("/")[-1]
            if path == "/remove-reread":
                assert query["_method"] == "delete" and "final" not in query
                reads[:] = [read for read in reads if read[0] != id]
            elif path == "/read_instances":
                name = "new_read_instance"
                self.add_read(query["book_id"], sent(name, "start_"), sent(name), user)
            else:
                name = "read_instance"
                next(read for read in reads if read[0] == id)[1:] = [sent(name, "start_"), sent(name)]
            self.actions.append({"book": query["book_id"], "reads": path.split("/")[1]})
            self.used_by.append(user)
        if path.endswith("/edit"):
            read = next(read for read in reads if read[0] == path.split("/")[2])
            return ('<turbo-stream><template>' + form(
                "read_instance", f"edit_read_instance_{read[0]}", f"/read_instances/{read[0]}", "Update", *read[1:]
            ) + "</template></turbo-stream>")
        rows = ""
        for id, start, finish in reads:
            text = f"{shown(start)} to {shown(finish)}" if start and finish else shown(finish)
            text = text or (f"Started {shown(start)}" if start else "No date")
            final = "&amp;final=true" if len(reads) == 1 else ""
            rows += f"""<div><span> <span>{text}</span></span> <span>
                <a data-method="get" href="/read_instances/{id}/edit?book_id={query["book_id"]}"></a>
                <a data-method="delete"
                   href="/remove-reread?book_id={query["book_id"]}{final}&amp;read_instance_id={id}"></a></span></div>"""
        return ('<meta name="csrf-token" content="token">' + rows + form(
            "new_read_instance", "new_read_instance", "/read_instances", "Add reread" if reads else "Add read"))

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
                self._move(user, query["book"], query["shelf"])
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
            current = library.get(uuid)

            def button(shelf):
                text = "rereading" if (shelf, current) == ("currently reading", "read") else shelf
                html = (f'<button type="button" class="read-status-button" onclick="location.href=\'/did?book={uuid}'
                        f'&shelf={shelf}\'">{self.button_text(text)}</button>')
                action = f"/update-status.js?book_id={uuid}&status={shelf.replace(' ', '-')}"
                return f'<form class="button_to" action="{action}">{html}</form>' if self.shelf_forms else html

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
                <div id="more" hidden><button class="read-status-button" type="button"
                    onclick="location.href='/did?removed={uuid}'">Remove book</button>{options}</div></div>
                <div id="cookies-popup" style="position: fixed; inset: 0; z-index: 99">We use cookies</div>
                <a href="/reviews/new?book_id={uuid}">Add review</a>"""
        if path.startswith("/read_instances") or path == "/remove-reread":
            return nav + self._read_history(user, path, query)
        if path == "/reviews/new":
            stars = "".join(f"<option>{n}</option>" for n in range(6))
            return f"""{nav}<select id="stars_integer">{stars}</select><div contenteditable=true>&nbsp;</div>
                <button onclick="location.href = `/did?book={query["book_id"]}`
                    + `&stars=${{document.querySelector('select').value}}`
                    + `&review=${{document.querySelector('[contenteditable]').innerText}}`">Add Review</button>"""
        return f"{nav}<p>Hi there, reader</p>"
