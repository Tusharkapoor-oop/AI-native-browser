"""Request and cosmetic ad/tracker blocking for the opt-in browser.

This module is a content filter, not an anti-bot tool. It never bypasses
CAPTCHAs, challenge pages, allowlists, approvals or the egress policy. It only
aborts matching network requests and injects conservative CSS to hide common
ad slots.

Domain matching is suffix-based on label boundaries, so ``notdoubleclick.net``
is not blocked by the built-in ``doubleclick.net`` entry. An explicit allow
list takes precedence over both the built-in list and extra domains.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

# Curated, conservative suffix list of well-known ad, analytics and tracker
# networks. It is intentionally not a complete EasyList replacement: callers
# can add more hosts with ``browser_adblock_extra_domains``.
DEFAULT_BLOCKED_DOMAINS: tuple[str, ...] = (
    "2mdn.net",
    "adform.net",
    "adkernel.com",
    "adnxs.com",
    "adpushup.com",
    "adroll.com",
    "adsafeprotected.com",
    "adservice.google.com",
    "adsrvr.org",
    "adtelligent.com",
    "advertising.com",
    "amazon-adsystem.com",
    "amobee.com",
    "applovin.com",
    "appnexus.com",
    "bidswitch.net",
    "bluekai.com",
    "buysellads.com",
    "carbonads.com",
    "casalemedia.com",
    "contextweb.com",
    "criteo.com",
    "criteo.net",
    "crwdcntrl.net",
    "demdex.net",
    "dotomi.com",
    "doubleclick.net",
    "ezoic.net",
    "exelator.com",
    "facebook.net",
    "gemius.pl",
    "google-analytics.com",
    "googleadservices.com",
    "googlesyndication.com",
    "googlesyndication.net",
    "googletagmanager.com",
    "googletagservices.com",
    "hotjar.com",
    "indexww.com",
    "inmobi.com",
    "lijit.com",
    "loopme.me",
    "mathtag.com",
    "media.net",
    "mgid.com",
    "mixpanel.com",
    "moatads.com",
    "mopub.com",
    "nativo.com",
    "openx.net",
    "outbrain.com",
    "pubmatic.com",
    "quantserve.com",
    "revcontent.com",
    "rubiconproject.com",
    "scorecardresearch.com",
    "segment.io",
    "sharethrough.com",
    "simpli.fi",
    "smartadserver.com",
    "sonobi.com",
    "sovrn.com",
    "spotxchange.com",
    "taboola.com",
    "teads.tv",
    "tremorhub.com",
    "turn.com",
    "unityads.unity3d.com",
    "yieldlab.net",
    "yieldmo.com",
    "zedo.com",
    "zergnet.com",
)

# Conservative cosmetic selectors: exact class names or clearly ad-specific
# id/attribute prefixes, never a broad ``[id*="ad"]`` pattern that would hide
# unrelated page content (headers, downloads, shadows, ...).
COSMETIC_CSS = (
    ".adsbygoogle,ins.adsbygoogle,"
    "[id^='google_ads'],[id^='div-gpt-ad'],"
    "[id^='ad-slot'],[id^='ad_banner'],[id^='ad-banner'],"
    "[data-ad-slot],"
    ".advertisement,.ad-banner,.ad-wrapper,.ad-slot,.sponsored-ad,"
    "iframe[src*='doubleclick.net'],"
    "iframe[src*='googlesyndication.com'],"
    "iframe[src*='amazon-adsystem.com'],"
    "iframe[src*='taboola.com'],"
    "iframe[src*='outbrain.com']"
)

_STYLE_ID = "weblens-adblock-style"
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_SPLIT_RE = re.compile(r"[\s,;]+")


def normalize_domain(entry: str) -> str | None:
    """Return a bare lowercase hostname from a domain or URL entry.

    Accepts ``example.com``, ``*.example.com``, ``https://example.com/path``
    and ``example.com:8080``. Returns ``None`` for an empty or malformed entry
    so one bad configuration item cannot break ad blocking entirely.
    """
    raw = str(entry or "").strip().lower()
    if not raw:
        return None
    try:
        host = urlsplit(raw).hostname if "://" in raw else urlsplit("//" + raw).hostname
    except ValueError:
        return None
    host = str(host or "").strip().lower().strip(".")
    if host.startswith("*."):
        host = host[2:]
    if not host or not _DOMAIN_RE.fullmatch(host):
        return None
    return host


def parse_domain_list(raw: str) -> tuple[str, ...]:
    """Parse a comma/whitespace/semicolon-separated domain list."""
    result: list[str] = []
    seen: set[str] = set()
    for token in _SPLIT_RE.split(str(raw or "")):
        domain = normalize_domain(token)
        if domain is not None and domain not in seen:
            seen.add(domain)
            result.append(domain)
    return tuple(result)


def cosmetic_init_script(css: str = COSMETIC_CSS) -> str:
    """Return a small init script that injects the cosmetic CSS once per page."""
    return f"""
(() => {{
  const css = {json.dumps(css)};
  const id = {json.dumps(_STYLE_ID)};
  const add = () => {{
    try {{
      if (document.getElementById(id)) return;
      const style = document.createElement('style');
      style.id = id;
      style.textContent = css;
      (document.head || document.documentElement).appendChild(style);
    }} catch (e) {{}}
  }};
  if (document.readyState === 'loading') {{
    document.addEventListener('DOMContentLoaded', add, {{ once: true }});
  }} else {{
    add();
  }}
}})();
"""


class AdBlocker:
    """Suffix-based ad/tracker host filter plus optional cosmetic rules."""

    def __init__(self, blocked: Iterable[str] = (), allowed: Iterable[str] = ()) -> None:
        self.blocked = frozenset(d for d in (normalize_domain(x) for x in blocked) if d)
        self.allowed = frozenset(d for d in (normalize_domain(x) for x in allowed) if d)
        # ``str.endswith`` accepts a tuple and scans it in C, so per-request
        # matching is one C call over precomputed suffixes instead of a Python
        # generator allocating "." + domain for every entry on every request.
        self._blocked_suffixes = tuple(sorted({"." + d for d in self.blocked}))
        self._allowed_suffixes = tuple(sorted({"." + d for d in self.allowed}))

    @classmethod
    def from_settings(cls, settings: Any) -> AdBlocker:
        """Build a blocker from the browser adblock settings fields."""
        extra = parse_domain_list(str(getattr(settings, "browser_adblock_extra_domains", "") or ""))
        allowed = parse_domain_list(str(getattr(settings, "browser_adblock_allow_domains", "") or ""))
        return cls((*DEFAULT_BLOCKED_DOMAINS, *extra), allowed)

    @staticmethod
    def _matches(host: str, domains: frozenset[str], suffixes: tuple[str, ...] = ()) -> bool:
        if host in domains:
            return True
        return bool(suffixes) and host.endswith(suffixes)

    def blocks_host(self, host: str) -> bool:
        """True when ``host`` is blocked and not rescued by the allow list."""
        candidate = str(host or "").strip().lower().strip(".")
        if not candidate:
            return False
        if self._matches(candidate, self.allowed, self._allowed_suffixes):
            return False
        return self._matches(candidate, self.blocked, self._blocked_suffixes)

    def blocks_url(self, url: str) -> bool:
        """True when an http(s) request URL belongs to a blocked host."""
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if parts.scheme not in {"http", "https"}:
            return False
        host = parts.hostname or ""
        return self.blocks_host(host)


__all__ = [
    "COSMETIC_CSS",
    "DEFAULT_BLOCKED_DOMAINS",
    "AdBlocker",
    "cosmetic_init_script",
    "normalize_domain",
    "parse_domain_list",
]
