"""Tests for loading configuration."""

import pytest

from sync.config import load_config


@pytest.fixture(autouse=True)
def single_account(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # Away from any real .env
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    for name in ("GOODREADS_EMAIL", "GOODREADS_PASSWORD", "STORYGRAPH_EMAIL", "STORYGRAPH_PASSWORD"):
        monkeypatch.setenv(name, "x")


@pytest.mark.parametrize("value,headless", [(None, False), ("false", False), ("true", True)])
def test_browser_is_visible_unless_headless_is_asked_for(monkeypatch, value, headless):
    if value is None:
        monkeypatch.delenv("HEADLESS", raising=False)
    else:
        monkeypatch.setenv("HEADLESS", value)
    assert load_config().headless is headless
