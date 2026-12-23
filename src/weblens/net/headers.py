"""Realistic, rotating browser headers for managed scraping.

Keeps User-Agent, sec-ch-ua*, and Accept-Language consistent per profile so
requests do not look like a naive bot mixing headers from different browsers.
"""

from __future__ import annotations

import hashlib
import importlib.util
from dataclasses import dataclass
from typing import Literal

BrowserFamily = Literal["chrome", "firefox", "safari"]


def _brotli_available() -> bool:
    """Whether the installed HTTP stack can decode Brotli bodies.

    httpx only registers a Brotli decoder when ``brotli`` or ``brotlicffi`` is
    importable. Advertising ``br`` without one makes servers send compressed
    bytes that the transport cannot decode, so every parser sees binary garbage
    and silently returns zero results (Bing, Yahoo and DDG Lite all do this).
    """
    return importlib.util.find_spec("brotli") is not None or importlib.util.find_spec("brotlicffi") is not None


def accept_encoding() -> str:
    """Content encodings this client can actually decode, most preferred first."""
    return "gzip, deflate, br" if _brotli_available() else "gzip, deflate"


@dataclass(frozen=True)
class HeaderProfile:
    user_agent: str
    accept_language: str
    sec_ch_ua: str
    sec_ch_ua_mobile: str
    sec_ch_ua_platform: str


# Realistic recent desktop browser pools. Versions are kept in a modern range.
_PROFILES: dict[BrowserFamily, list[HeaderProfile]] = {
    "chrome": [
        HeaderProfile(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            accept_language="en-US,en;q=0.9",
            sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"Windows"',
        ),
        HeaderProfile(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
            ),
            accept_language="en-US,en;q=0.9",
            sec_ch_ua='"Google Chrome";v="130", "Chromium";v="130", "Not_A Brand";v="24"',
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"macOS"',
        ),
        HeaderProfile(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            accept_language="en-US,en;q=0.9",
            sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"Linux"',
        ),
    ],
    "firefox": [
        HeaderProfile(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"),
            accept_language="en-US,en;q=0.9",
            sec_ch_ua='"Not)A;Brand";v="24", "Firefox";v="133"',
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"Windows"',
        ),
        HeaderProfile(
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:132.0) Gecko/20100101 Firefox/132.0"),
            accept_language="en-US,en;q=0.9",
            sec_ch_ua='"Not)A;Brand";v="24", "Firefox";v="132"',
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"macOS"',
        ),
    ],
    "safari": [
        HeaderProfile(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                "(KHTML, like Gecko) Version/17.5 Safari/605.1.15"
            ),
            accept_language="en-US,en;q=0.9",
            sec_ch_ua='"Safari";v="17.5"',
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"macOS"',
        ),
    ],
}


class HeaderRotator:
    """Select a deterministic browser profile per host + optional jitter index."""

    def __init__(
        self,
        *,
        default_family: BrowserFamily = "chrome",
        accept_language: str | None = None,
    ) -> None:
        self.default_family: BrowserFamily = default_family
        self.accept_language = accept_language or "en-US,en;q=0.9"

    def profile(
        self,
        host: str,
        *,
        browser_family: BrowserFamily | None = None,
        jitter: int = 0,
    ) -> HeaderProfile:
        family = browser_family or self.default_family
        pool = _PROFILES.get(family)
        if not pool:
            family = self.default_family
            pool = _PROFILES[family]
        # Distinguish hosts but keep the pool large enough that small changes
        # spread them across different profiles.  A host with the same
        # ``hash(host) % len(pool)`` as another will share a profile; that is
        # acceptable as long as the mapping is stable and visibly varies with
        # host.  Use a byte-slice that is guaranteed not to collide for adjacent
        # integer jitter values.
        hash_input = f"weblens:{host.lower().strip()}:{jitter}"
        digest = hashlib.sha256(hash_input.encode()).digest()
        idx = int.from_bytes(digest[:16], "big") % len(pool)
        return pool[idx]

    def fetch_headers(
        self,
        host: str,
        *,
        browser_family: BrowserFamily | None = None,
        jitter: int = 0,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        prof = self.profile(host, browser_family=browser_family, jitter=jitter)
        headers = {
            "User-Agent": prof.user_agent,
            "Accept-Language": self.accept_language,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Encoding": accept_encoding(),
            "DNT": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
            "sec-ch-ua": prof.sec_ch_ua,
            "sec-ch-ua-mobile": prof.sec_ch_ua_mobile,
            "sec-ch-ua-platform": prof.sec_ch_ua_platform,
        }
        for key, value in (extra or {}).items():
            key_lower = key.lower()
            # Update an existing header using its canonical casing; this keeps
            # ``Authorization``/`Cookie`/etc. casing consistent with httpx.
            existing_key = next((k for k in headers if k.lower() == key_lower), None)
            target_key = existing_key if existing_key else key.title()
            headers[target_key] = value
        return headers

    def browser_context_kwargs(
        self,
        host: str,
        *,
        browser_family: BrowserFamily | None = None,
        jitter: int = 0,
        locale: str | None = None,
    ) -> dict[str, object]:
        prof = self.profile(host, browser_family=browser_family, jitter=jitter)
        return {
            "user_agent": prof.user_agent,
            "locale": locale or "en-US",
            "extra_http_headers": {
                "Accept-Language": self.accept_language,
                "sec-ch-ua": prof.sec_ch_ua,
                "sec-ch-ua-mobile": prof.sec_ch_ua_mobile,
                "sec-ch-ua-platform": prof.sec_ch_ua_platform,
            },
        }
