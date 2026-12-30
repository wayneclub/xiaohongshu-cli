"""Legitimate-use defaults: persistent cooldown, search cache, no prewarm."""

import time

import pytest

from xhs_cli.client import XhsClient
from xhs_cli.exceptions import NeedVerifyError, XhsApiError
from xhs_cli.rate_state import (
    cooldown_remaining,
    load_rate_state,
    record_verification,
    save_rate_state,
)
from xhs_cli.search_cache import cache_key, get_cached_search, put_cached_search


def test_cooldown_persists_across_processes(tmp_path):
    state_path = tmp_path / "rate_state.json"
    state = record_verification({}, now=1000.0)
    save_rate_state(state, state_path)

    loaded = load_rate_state(state_path)
    assert loaded["verify_count"] == 1
    assert cooldown_remaining(loaded, now=1000.0) == 300
    assert cooldown_remaining(loaded, now=2000.0) == 0


def test_cooldown_is_progressive_and_capped():
    state = {}
    now = 0.0
    for expected in (300, 600, 1200, 2400, 3600, 3600):
        state = record_verification(state, now=now)
        assert state["cooldown_until"] - now == expected
        now = state["cooldown_until"]


def test_client_hard_stops_during_cooldown(tmp_path):
    state_path = tmp_path / "rate_state.json"
    save_rate_state(record_verification({}, now=time.time()), state_path)
    client = XhsClient({"a1": "a"}, request_delay=0, rate_state_path=state_path)
    try:
        with pytest.raises(NeedVerifyError, match="cooldown"):
            client._check_cooldown_and_budget()
    finally:
        client.close()


def test_client_request_budget(tmp_path):
    client = XhsClient(
        {"a1": "a"}, request_delay=0, request_budget=2,
        rate_state_path=tmp_path / "rate_state.json",
    )
    try:
        client._request_count = 2
        with pytest.raises(XhsApiError, match="budget"):
            client._check_cooldown_and_budget()
    finally:
        client.close()


def test_search_cache_hit_and_expiry(tmp_path):
    cache_path = tmp_path / "search_cache.json"
    key = cache_key("京都拍照", "general", 0, 1)
    put_cached_search(key, {"items": [1, 2]}, path=cache_path, now=1000.0)
    assert get_cached_search(key, path=cache_path, now=2000.0) == {"items": [1, 2]}
    assert get_cached_search(key, path=cache_path, now=1000.0 + 7 * 3600) is None


def test_search_uses_cache_without_network(tmp_path, monkeypatch):
    cache_path = tmp_path / "search_cache.json"
    key = cache_key("京都拍照", "general", 0, 1)
    put_cached_search(key, {"items": [{"id": "cached"}]}, path=cache_path)

    import xhs_cli.client_mixins as mixins

    monkeypatch.setattr(mixins, "get_cached_search", lambda k: get_cached_search(k, path=cache_path))
    client = XhsClient({"a1": "a"}, request_delay=0, rate_state_path=tmp_path / "r.json")
    try:
        def _boom(*args, **kwargs):
            raise AssertionError("network must not be touched on cache hit")

        client._main_api_post = _boom
        result = client.search_notes("京都拍照")
        assert result == {"items": [{"id": "cached"}]}
    finally:
        client.close()


def test_search_prewarm_off_by_default(tmp_path, monkeypatch):
    import xhs_cli.client_mixins as mixins

    monkeypatch.setattr(mixins, "get_cached_search", lambda k: None)
    monkeypatch.setattr(mixins, "put_cached_search", lambda k, r: None)
    client = XhsClient({"a1": "a"}, request_delay=0, rate_state_path=tmp_path / "r.json")
    calls = []
    try:
        def _post(uri, data, header_overrides=None):
            calls.append(uri)
            return {"items": []}

        client._main_api_post = _post
        client._main_api_get = lambda uri, params=None: calls.append(uri)
        client.search_notes("京都拍照", use_cache=False)
        assert calls == ["/api/sns/web/v1/search/notes"]
    finally:
        client.close()


def test_search_page_cap(tmp_path):
    client = XhsClient({"a1": "a"}, request_delay=0, rate_state_path=tmp_path / "r.json")
    try:
        with pytest.raises(XhsApiError, match="page"):
            client.search_notes("京都拍照", page=11)
    finally:
        client.close()
