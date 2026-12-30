"""
XHS API client transport, signing, and retry primitives.

Domain-specific endpoint methods live in ``client_mixins.py``.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any

import httpx

from .client_mixins import (
    AuthEndpointsMixin,
    CreatorEndpointsMixin,
    InteractionEndpointsMixin,
    NotificationEndpointsMixin,
    ReadingEndpointsMixin,
    SocialEndpointsMixin,
)
from .constants import (
    CHROME_VERSION,
    CREATOR_HOST,
    EDITH_HOST,
    HOME_URL,
    REDNOTE_API_HOST,
    REDNOTE_DOMAIN,
    REDNOTE_HOME_URL,
    SESSION_DOMAIN_KEY,
    USER_AGENT,
)
from .cookies import cookies_to_string
from .creator_signing import sign_creator
from .exceptions import (
    IpBlockedError,
    NeedVerifyError,
    SessionExpiredError,
    SignatureError,
    XhsApiError,
)
from .rate_state import (
    clear_verification,
    cooldown_remaining,
    load_rate_state,
    record_request,
    record_verification,
    save_rate_state,
)
from .signing import build_get_uri, sign_main_api

logger = logging.getLogger(__name__)

# Conservative defaults for legitimate personal use.
DEFAULT_REQUEST_DELAY_S = 2.0
DEFAULT_REQUEST_BUDGET = 60


def _sanitize_no_proxy() -> None:
    """Drop NO_PROXY entries httpx cannot parse (e.g. bare IPv6 literals).

    Some environments ship NO_PROXY with a bare ``::1`` entry, which makes
    httpx raise InvalidURL before any request is made.
    """
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw:
            continue
        entries = [e.strip() for e in raw.split(",") if e.strip()]
        cleaned = [e for e in entries if not (":" in e and not e.startswith("["))]
        if cleaned != entries:
            os.environ[key] = ",".join(cleaned) if cleaned else "localhost,127.0.0.1"


class _CurlCffiTransport:
    """curl_cffi session with Chrome TLS impersonation, httpx-shaped API."""

    def __init__(self, timeout: float):
        from curl_cffi import requests as curl_requests

        self._session = curl_requests.Session(impersonate="chrome")
        self._timeout = timeout

    def request(self, method: str, url: str, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        if "content" in kwargs:
            kwargs["data"] = kwargs.pop("content")
        return self._session.request(method, url, **kwargs)

    def close(self) -> None:
        self._session.close()


def _make_transport(timeout: float):
    """Prefer Chrome-impersonating transport so TLS matches the UA headers."""
    _sanitize_no_proxy()
    try:
        return _CurlCffiTransport(timeout)
    except Exception as exc:  # ImportError or missing binary wheel
        logger.debug("curl_cffi unavailable, falling back to httpx: %s", exc)
        return httpx.Client(timeout=timeout, follow_redirects=True)


class XhsClient(
    ReadingEndpointsMixin,
    InteractionEndpointsMixin,
    CreatorEndpointsMixin,
    SocialEndpointsMixin,
    NotificationEndpointsMixin,
    AuthEndpointsMixin,
):
    """Xiaohongshu API client with automatic signing, rate limiting, and retry."""

    def __init__(
        self,
        cookies: dict[str, str],
        timeout: float = 30.0,
        request_delay: float = DEFAULT_REQUEST_DELAY_S,
        max_retries: int = 3,
        request_budget: int = DEFAULT_REQUEST_BUDGET,
        rate_state_path=None,
    ):
        self.cookies = cookies
        # Overseas sessions live on rednote.com (id_token present) and only
        # work against webapi.rednote.com; mainland sessions use edith.
        self.session_domain = (
            cookies.get(SESSION_DOMAIN_KEY)
            or (REDNOTE_DOMAIN if cookies.get("id_token") else "xiaohongshu.com")
        )
        self.api_host = REDNOTE_API_HOST if self.session_domain == REDNOTE_DOMAIN else EDITH_HOST
        self.home_url = REDNOTE_HOME_URL if self.session_domain == REDNOTE_DOMAIN else HOME_URL
        self._http = _make_transport(timeout)
        self._request_delay = request_delay
        self._base_request_delay = request_delay
        self._max_retries = max_retries
        self._request_budget = request_budget
        self._rate_state_path = rate_state_path
        self._rate_state = load_rate_state(rate_state_path)
        self._verify_count = int(self._rate_state.get("verify_count", 0) or 0)
        self._request_count = 0
        self._last_request_time = float(self._rate_state.get("last_request_at", 0) or 0)

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _rate_limit_delay(self) -> None:
        """Enforce minimum delay with Gaussian jitter to mimic human browsing."""
        if self._request_delay <= 0:
            return
        elapsed = time.time() - self._last_request_time
        if elapsed < self._request_delay:
            jitter = max(0, random.gauss(0.3, 0.15))
            if random.random() < 0.05:
                jitter += random.uniform(2.0, 5.0)
            sleep_time = self._request_delay - elapsed + jitter
            logger.debug("Rate-limit delay: %.2fs", sleep_time)
            time.sleep(sleep_time)

    def _mark_request(self) -> None:
        self._last_request_time = time.time()
        self._request_count += 1
        record_request(self._rate_state, self._last_request_time)
        try:
            save_rate_state(self._rate_state, self._rate_state_path)
        except OSError as exc:
            logger.debug("Could not persist rate state: %s", exc)

    def _check_cooldown_and_budget(self) -> None:
        """Hard-stop during verification cooldown or over request budget.

        Legitimate use means stopping when the platform asks for
        verification and letting the user complete it in their browser,
        not retrying through it.
        """
        remaining = cooldown_remaining(self._rate_state)
        if remaining > 0:
            retry_at = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(time.time() + remaining)
            )
            raise NeedVerifyError(
                verify_type="cooldown",
                verify_uuid="",
                message=(
                    "Verification cooldown active. Please complete verification "
                    f"in your browser, then retry after {retry_at} "
                    f"({int(remaining)}s remaining). Not retrying automatically."
                ),
            )
        if self._request_count >= self._request_budget:
            raise XhsApiError(
                f"Request budget for this run reached ({self._request_budget}). "
                "Stop here and continue later; raise --budget only if you "
                "really need more in one run.",
                code="request_budget_exceeded",
            )

    def _signing_cookies(self) -> dict[str, str]:
        return {
            k: v for k, v in self.cookies.items()
            if not k.startswith("_") and k != "saved_at"
        }

    def _base_headers(self) -> dict[str, str]:
        return {
            "user-agent": USER_AGENT,
            "content-type": "application/json;charset=UTF-8",
            "cookie": cookies_to_string(self.cookies),
            "origin": self.home_url,
            "referer": f"{self.home_url}/",
            "sec-ch-ua": f'"Not:A-Brand";v="99", "Google Chrome";v="{CHROME_VERSION}", "Chromium";v="{CHROME_VERSION}"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "dnt": "1",
            "priority": "u=1, i",
        }

    def _handle_response(self, resp: httpx.Response) -> Any:
        if resp.status_code in (461, 471):
            record_verification(self._rate_state)
            self._verify_count = int(self._rate_state.get("verify_count", 0) or 0)
            try:
                save_rate_state(self._rate_state, self._rate_state_path)
            except OSError as exc:
                logger.debug("Could not persist rate state: %s", exc)
            remaining = cooldown_remaining(self._rate_state)
            retry_at = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(time.time() + remaining)
            )
            logger.warning(
                "Verification required (count=%d); cooling down until %s",
                self._verify_count, retry_at,
            )
            raise NeedVerifyError(
                verify_type=resp.headers.get("verifytype", "unknown"),
                verify_uuid=resp.headers.get("verifyuuid", "unknown"),
                message=(
                    "Platform verification required. Please open Xiaohongshu "
                    "in your browser and complete verification, then retry "
                    f"after {retry_at}. Not retrying automatically."
                ),
            )

        if self._verify_count:
            clear_verification(self._rate_state)
            self._verify_count = 0
            try:
                save_rate_state(self._rate_state, self._rate_state_path)
            except OSError:
                pass
        text = resp.text
        if not text:
            return None

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise XhsApiError(f"Non-JSON response: {text[:200]}") from None

        if data.get("success"):
            return data.get("data", data.get("success"))

        code = data.get("code")
        if code == 300012:
            raise IpBlockedError()
        if code == 300015:
            raise SignatureError()
        if code == -100:
            raise SessionExpiredError()

        raise XhsApiError(
            f"API error: {json.dumps(data)[:300]}",
            code=code,
            response=data,
        )

    def _merge_response_cookies(self, resp: httpx.Response) -> None:
        """Persist response cookies back into the in-memory session jar."""
        for name, value in resp.cookies.items():
            if not value:
                continue
            self.cookies[name] = value

    def _request_with_retry(self, method: str, url: str, **kwargs):
        self._check_cooldown_and_budget()
        self._rate_limit_delay()
        last_exc: Exception | None = None

        for attempt in range(self._max_retries):
            try:
                resp = self._http.request(method, url, **kwargs)
                self._merge_response_cookies(resp)
                self._mark_request()
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = (2 ** attempt) + random.uniform(0, 1)
                    logger.warning(
                        "HTTP %d from %s, retrying in %.1fs (attempt %d/%d)",
                        resp.status_code, url[:80], wait, attempt + 1, self._max_retries,
                    )
                    time.sleep(wait)
                    continue
                return resp
            except Exception as exc:  # httpx / curl_cffi transport errors
                if isinstance(exc, (NeedVerifyError, XhsApiError)):
                    raise
                last_exc = exc
                wait = (2 ** attempt) + random.uniform(0, 1)
                logger.warning(
                    "Network error: %s, retrying in %.1fs (attempt %d/%d)",
                    exc, wait, attempt + 1, self._max_retries,
                )
                time.sleep(wait)

        if last_exc:
            raise XhsApiError(f"Request failed after {self._max_retries} retries: {last_exc}") from last_exc
        raise XhsApiError(f"Request failed after {self._max_retries} retries: HTTP {resp.status_code}")

    def _main_api_get(
        self,
        uri: str,
        params: dict[str, str | int | list[str]] | None = None,
    ) -> Any:
        sign_headers = sign_main_api("GET", uri, self._signing_cookies(), params=params)
        full_uri = build_get_uri(uri, params)
        url = f"{self.api_host}{full_uri}"
        logger.debug("GET %s", url)
        resp = self._request_with_retry("GET", url, headers={**self._base_headers(), **sign_headers})
        return self._handle_response(resp)

    def _main_api_post(
        self,
        uri: str,
        data: dict[str, Any],
        header_overrides: dict[str, str] | None = None,
    ) -> Any:
        sign_headers = sign_main_api("POST", uri, self._signing_cookies(), payload=data)
        url = f"{self.api_host}{uri}"
        headers = {**self._base_headers(), **sign_headers}
        if header_overrides:
            headers.update(header_overrides)
        logger.debug("POST %s", url)
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        resp = self._request_with_retry("POST", url, headers=headers, content=body)
        return self._handle_response(resp)

    def _creator_host(self, uri: str) -> str:
        return CREATOR_HOST if uri.startswith("/api/galaxy/") else self.api_host

    def _creator_get(
        self,
        uri: str,
        params: dict[str, str | int] | None = None,
    ) -> Any:
        full_uri = build_get_uri(uri, params)
        sign = sign_creator(f"url={full_uri}", None, self.cookies["a1"])
        host = self._creator_host(uri)
        url = f"{host}{full_uri}"
        headers = {
            **self._base_headers(),
            "x-s": sign["x-s"],
            "x-t": sign["x-t"],
            "origin": CREATOR_HOST,
            "referer": f"{CREATOR_HOST}/",
        }
        logger.debug("Creator GET %s", url)
        resp = self._request_with_retry("GET", url, headers=headers)
        return self._handle_response(resp)

    def _creator_post(self, uri: str, data: dict[str, Any]) -> Any:
        sign = sign_creator(f"url={uri}", data, self.cookies["a1"])
        host = self._creator_host(uri)
        url = f"{host}{uri}"
        headers = {
            **self._base_headers(),
            "x-s": sign["x-s"],
            "x-t": sign["x-t"],
            "origin": CREATOR_HOST,
            "referer": f"{CREATOR_HOST}/",
        }
        logger.debug("Creator POST %s", url)
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        resp = self._request_with_retry("POST", url, headers=headers, content=body)
        return self._handle_response(resp)
