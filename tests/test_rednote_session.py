"""P0: overseas (rednote.com) session handling.

Overseas QR logins land on rednote.com with an id_token while
xiaohongshu.com stays guest. The CLI must export the rednote cookie set,
route API calls to webapi.rednote.com, and fail closed on guest sessions.
"""

from xhs_cli.client import XhsClient
from xhs_cli.constants import SESSION_DOMAIN_KEY
from xhs_cli.cookies import cookies_to_string, select_session_cookies
from xhs_cli.qr_login import _normalize_browser_cookies


def test_normalize_prefers_rednote_set_with_id_token():
    cookies = _normalize_browser_cookies([
        {"name": "a1", "value": "guest-a1", "domain": ".xiaohongshu.com"},
        {"name": "web_session", "value": "guest-session", "domain": ".xiaohongshu.com"},
        {"name": "a1", "value": "rednote-a1", "domain": ".rednote.com"},
        {"name": "web_session", "value": "rednote-session", "domain": ".rednote.com"},
        {"name": "id_token", "value": "rednote-id-token", "domain": ".rednote.com"},
        {"name": "customer-sso-sid", "value": "skip-me", "domain": ".rednote.com"},
    ])

    assert cookies["a1"] == "rednote-a1"
    assert cookies["web_session"] == "rednote-session"
    assert cookies["id_token"] == "rednote-id-token"
    assert "customer-sso-sid" not in cookies
    assert cookies[SESSION_DOMAIN_KEY] == "rednote.com"


def test_normalize_mainland_session_stays_xiaohongshu():
    cookies = _normalize_browser_cookies([
        {"name": "a1", "value": "a1-value", "domain": ".xiaohongshu.com"},
        {"name": "web_session", "value": "session-value", "domain": ".xiaohongshu.com"},
        {"name": "a1", "value": "rednote-guest-a1", "domain": ".rednote.com"},
    ])

    assert cookies["a1"] == "a1-value"
    assert cookies[SESSION_DOMAIN_KEY] == "xiaohongshu.com"


def test_select_session_cookies_empty():
    assert select_session_cookies([]) == {}
    assert select_session_cookies([("a1", "x", "example.com")]) == {}


def test_client_routes_rednote_session_to_webapi():
    client = XhsClient(
        {"a1": "a", "web_session": "s", "id_token": "t", SESSION_DOMAIN_KEY: "rednote.com"},
        request_delay=0,
    )
    assert client.api_host == "https://webapi.rednote.com"
    assert client.home_url == "https://www.rednote.com"
    headers = client._base_headers()
    assert headers["origin"] == "https://www.rednote.com"
    assert SESSION_DOMAIN_KEY not in headers["cookie"]
    client.close()


def test_client_routes_mainland_session_to_edith():
    client = XhsClient({"a1": "a", "web_session": "s"}, request_delay=0)
    assert client.api_host == "https://edith.xiaohongshu.com"
    assert client.home_url == "https://www.xiaohongshu.com"
    client.close()


def test_client_infers_rednote_from_id_token():
    client = XhsClient({"a1": "a", "web_session": "s", "id_token": "t"}, request_delay=0)
    assert client.session_domain == "rednote.com"
    client.close()


def test_cookies_to_string_skips_metadata():
    header = cookies_to_string(
        {"a1": "a", SESSION_DOMAIN_KEY: "rednote.com", "saved_at": "123"}
    )
    assert header == "a1=a"
