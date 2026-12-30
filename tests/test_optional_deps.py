"""Browser deps are optional: core login/search must work without them."""
import sys
import tomllib
from pathlib import Path

import pytest

from xhs_cli import cookies, qr_login

ROOT = Path(__file__).resolve().parent.parent


def test_browser_deps_are_optional():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    core = " ".join(data["project"]["dependencies"]).lower()
    assert "camoufox" not in core
    assert "browser-cookie3" not in core
    browser = " ".join(data["project"]["optional-dependencies"]["browser"]).lower()
    assert "camoufox" in browser
    assert "browser-cookie3" in browser


def test_missing_camoufox_gives_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "camoufox", None)
    with pytest.raises(qr_login.BrowserQrLoginUnavailable, match=r"xiaohongshu-cli\[browser\]"):
        qr_login._ensure_camoufox_ready()


def test_missing_browser_cookie3_extract_returns_none(monkeypatch):
    monkeypatch.setitem(sys.modules, "browser_cookie3", None)
    cookies._available_browsers.cache_clear()
    try:
        assert cookies.extract_browser_cookies("auto") is None
    finally:
        cookies._available_browsers.cache_clear()
