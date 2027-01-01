"""Tests for updating the desktop app, against a stand-in for GitHub."""

import hashlib
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

pytest.importorskip("PySide6", reason="needs requirements-desktop.txt")

from desktop import updater

INSTALLER = b"new version" * 100_000


@pytest.fixture
def github(monkeypatch, tmp_path):
    """Serves the paths in the returned dictionary."""
    pages = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = pages.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("DATA_PATH", str(tmp_path / "data"))
    monkeypatch.setattr(updater, "LATEST_RELEASE", f"{address}/latest")
    monkeypatch.setattr(updater, "DOWNLOADS", f"{address}/download/")
    monkeypatch.setattr(updater, "__version__", "0.9.0")
    pages["address"] = address
    yield pages
    server.shutdown()
    server.server_close()


def release(github, version, **changes):
    asset = {
        "name": updater.installer_name(),
        "browser_download_url": f"{github['address']}/download/{version}/app",
        "digest": f"sha256:{hashlib.sha256(INSTALLER).hexdigest()}",
        **changes,
    }
    github["/latest"] = json.dumps({"tag_name": version, "assets": [asset]}).encode()
    github[f"/download/{version}/app"] = INSTALLER


def test_newer_release_is_downloaded(github):
    release(github, "v0.10.0")  # Newer than 0.9.0, though it sorts before it as text
    update = updater.find_update()
    assert update.version == "0.10.0"
    percentages = []
    path = updater.download(update, percentages.append)
    assert path.read_bytes() == INSTALLER
    assert percentages[-1] == 100


@pytest.mark.parametrize("version,changes", [
    ("v0.9.0", {}),
    ("v0.8.9", {}),
    ("nightly", {}),
    ("v1.0.0", {"name": "Something-Else.zip"}),
    ("v1.0.0", {"digest": None}),
    ("v1.0.0", {"browser_download_url": "https://example.com/app"}),
])
def test_unsuitable_releases_are_ignored(github, version, changes):
    release(github, version, **changes)
    assert updater.find_update() is None


def test_nothing_released_yet(github):
    assert updater.find_update() is None


def test_damaged_download_is_refused(github):
    release(github, "v1.0.0")
    update = updater.find_update()
    github["/download/v1.0.0/app"] = INSTALLER[:-1]
    with pytest.raises(updater.UpdateError, match="didn't download properly"):
        updater.download(update, lambda percent: None)
    assert not list((updater.data_root() / "updates").iterdir())


def test_real_addresses():
    assert updater.LATEST_RELEASE == (
        "https://api.github.com/repos/timbroder/Goodreads2Storygraph/releases/latest"
    )
    assert updater.DOWNLOADS == (
        "https://github.com/timbroder/Goodreads2Storygraph/releases/download/"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="only Macs use this script")
@pytest.mark.parametrize("mac_refuses_to_move,version_left,opened_with", [
    (None, "new", ""),
    ("*Books.app", "old", "--args --update-failed"),  # The old version
    ("*update.app", "old", "--args --update-failed"),  # The new one, once the old is out of the way
])
def test_mac_swap(tmp_path, mac_refuses_to_move, version_left, opened_with):
    apps, tools = tmp_path / "My Apps", tmp_path / "tools"
    app, new, opened = apps / "Books.app", apps / ".Books update.app", tmp_path / "opened"
    for folder, version in ((app, "old"), (new, "new")):
        folder.mkdir(parents=True)
        (folder / "version").write_text(version)
    tools.mkdir()
    (tools / "open").write_text(f'#!/bin/sh\necho "$@" > "{opened}"\n')
    if mac_refuses_to_move:
        (tools / "mv").write_text(
            f'#!/bin/sh\ncase "$1" in {mac_refuses_to_move}) exit 1;; esac\nexec /bin/mv "$@"\n'
        )
    for tool in tools.iterdir():
        tool.chmod(0o755)

    running_app = subprocess.Popen(["sleep", "60"])
    swap = subprocess.Popen(
        ["/bin/sh", "-c", updater.MAC_SWAP, "update", str(running_app.pid), str(app), str(new)],
        env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
    )
    try:
        time.sleep(0.5)
        assert (app / "version").read_text() == "old"  # Not while it's still open
    finally:
        running_app.kill()
        running_app.wait()
    assert swap.wait(20) == 0
    assert (app / "version").read_text() == version_left
    assert [path.name for path in apps.iterdir()] == ["Books.app"]  # Nothing left behind
    assert opened.read_text().strip() == f"{app} {opened_with}".strip()
