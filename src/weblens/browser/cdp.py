"""CDP-attached engine: drive an already-running Chromium-compatible browser.

``browser_backend="cdp"`` points WebLens at a Chrome DevTools Protocol endpoint
(Chrome started with ``--remote-debugging-port``, a container browser, or a
Chrome-compatible engine server that exposes CDP). WebLens connects with
Playwright's ``chromium.connect_over_cdp`` and then gives every session its own
fresh browser context --- so the browser's existing tabs, cookies and logins are
not inherited --- and installs the same per-request boundary the launched
Chromium engine uses:

* non-http(s) and userinfo URLs are aborted;
* every request (navigation, XHR, form post, script redirect) is checked
  against the destination policy, the session allowlist and the ad/tracker
  filter;
* images, media, fonts and stylesheets are aborted to keep pages small;
* popups are closed and their traffic aborted.

The CDP endpoint itself is the most privileged input in the system: anyone who
can reach it controls a browser. The URL is therefore restricted to loopback
(``127.0.0.1``/``localhost``/``::1``) with an explicit port, and credentials in
the URL are refused. ``doctor`` reports whether the endpoint is configured and
well-formed without ever echoing credentials.
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit

from ..config import Settings
from .engine import BrowserEngine
from .redaction import redact_url

__all__ = ["CDPEngine", "cdp_endpoint_error", "validate_cdp_url"]

_LOOPBACK_NAMES = frozenset({"localhost"})


def cdp_endpoint_error(raw: str) -> str:
    """Return ``""`` when ``raw`` is an acceptable CDP endpoint, else a reason."""
    url = str(raw or "").strip()
    if not url:
        return "browser_cdp_url is required when browser_backend='cdp'"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "browser_cdp_url is not a valid URL"
    if parts.scheme not in {"http", "https", "ws", "wss"}:
        return "browser_cdp_url must use http(s):// or ws(s)://"
    if parts.username or parts.password or "@" in (parts.netloc or ""):
        return "browser_cdp_url must not embed credentials"
    host = (parts.hostname or "").lower()
    if not host:
        return "browser_cdp_url has no host"
    loopback = host in _LOOPBACK_NAMES
    if not loopback:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
    if not loopback:
        return "browser_cdp_url must point at a loopback address (127.0.0.1, ::1 or localhost)"
    if port is None:
        return "browser_cdp_url must include an explicit port"
    return ""


def validate_cdp_url(raw: str) -> str:
    """Normalise a CDP endpoint or raise ``ValueError`` with a stable reason."""
    reason = cdp_endpoint_error(raw)
    if reason:
        raise ValueError(reason)
    return str(raw).strip().rstrip("/")


class CDPEngine(BrowserEngine):
    """Chromium engine attached to an external browser over CDP."""

    name = "cdp"

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.cdp_url = validate_cdp_url(str(getattr(settings, "browser_cdp_url", "") or ""))
        self._visible = False

    def capabilities(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "engine": "cdp",
            "javascript": True,
            "rendered": True,
            "interactive": True,
            "screenshot": True,
            "pdf": True,
            "cookies": True,
            "evaluate": True,
            "network_isolation": "per-session context + route policy + adblock",
        }

    def diagnostics(self) -> dict[str, Any]:
        """Credential-free description of the configured endpoint."""
        return {"cdp_url": redact_url(self.cdp_url)}

    async def _ensure(self) -> Any:
        if self._browser is not None:
            return self._browser
        async with self._lock:
            if self._browser is not None:
                return self._browser
            from playwright.async_api import async_playwright  # type: ignore[import-not-found,unused-ignore]

            try:
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url)
            except Exception:
                await self._stop_process()
                raise
            return self._browser

    async def reveal(self, page: Any) -> bool:
        # The attached browser belongs to someone else; WebLens does not own its
        # window and must not steal focus from whatever the operator is doing.
        return False

    async def _stop_process(self) -> None:
        # Closing a CDP connection disconnects; it does not terminate the
        # external browser. ``_proxy`` stays None for this engine.
        await super()._stop_process()
