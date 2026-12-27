"""WebLens' own live browsing engine: raw DevTools Protocol, no Playwright.

``browser_backend="devtools"`` drives a real Chrome/Chromium/Edge that WebLens
launches itself through :mod:`weblens.browser.devtools` (stdlib WebSocket +
CDP). It is the governed counterpart of the stock Playwright engine:

* one throwaway browser process per engine, one isolated browser context (own
  cookies/storage) per session;
* every request - navigation, XHR, form post, script redirect - is paused by
  CDP ``Fetch`` interception and checked against the destination policy, the
  session allowlist, the static-asset boundary and the ad/tracker filter;
* popups opened by session script are closed immediately;
* ``observe``/``extract`` reuse the same snapshot and selector extractors, and
  challenge pages stay ``blocked`` with a vendor label - never bypassed.

What is deliberately different from ``BrowserEngine``: nothing here imports
Playwright or needs Node. Any installed Chrome, Edge or Chromium (or a build
Playwright already downloaded) is enough, which is what makes a small,
single-runtime install possible on Windows, macOS and Linux.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..errors import BrowserDomainBlocked, BrowserError, BrowserStaleElement
from ..net.browser_proxy import BrowserEgressProxy
from ..net.headers import HeaderRotator
from ..net.ssrf import DestinationPolicy
from . import engine as engine_module
from .adblock import AdBlocker, cosmetic_init_script, site_cosmetic_script
from .devtools import CDPConnection, ChromiumProcess, find_browser, launch_chromium
from .engine import (
    _STEALTH_INIT,
    ActionKind,
    PageObservation,
    classify_challenge_vendor,
    detect_challenge,
    fatal_redirect,
    host_allowed,
    resolve_node,
    scroll_pixels,
)
from .extract import extract_from_html
from .redaction import redact_url

__all__ = ["DevToolsEngine", "DevToolsPage"]

# CDP resourceType spellings -> the lowercase vocabulary the adblock filter uses.
_CDP_RESOURCE_TYPES = {
    "document": "document",
    "stylesheet": "stylesheet",
    "image": "image",
    "media": "media",
    "font": "font",
    "script": "script",
    "texttrack": "texttrack",
    "xhr": "xhr",
    "fetch": "fetch",
    "eventsource": "eventsource",
    "websocket": "websocket",
    "manifest": "manifest",
}
_STATIC_TYPES = frozenset({"image", "media", "font", "stylesheet"})
_NAV_PLATFORMS = {"Windows": "Win32", "macOS": "MacIntel", "Linux": "Linux x86_64"}

_SETTLE_PROBE_JS = (
    "(() => [document.readyState, document.querySelectorAll('*').length,"
    " document.querySelectorAll('[aria-busy=\"true\"]').length])()"
)
# One evaluation returns the URL, readyState, HTML and title from the same
# instant, so a navigation that commits mid-read cannot be stitched together
# from an old URL and a half-parsed new document.
_READ_DOCUMENT_JS = """
(() => {
  const root = document.documentElement;
  return [
    location.href,
    document.readyState,
    root ? root.outerHTML : '',
    document.title || '',
  ];
})()
"""
# A synthetic click takes a renderer turn to become a navigation request; on a
# loaded CI runner that can be a few hundred milliseconds, so the in-page grace
# window is generous (it wakes immediately when either navigation event fires).
_ACTION_NAV_GRACE_S = 0.5
_ELEMENT_BOX_JS = """
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  try { el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'}); } catch (e) {}
  const r = el.getBoundingClientRect();
  const s = window.getComputedStyle(el);
  return {
    x: r.left + r.width / 2, y: r.top + r.height / 2, width: r.width, height: r.height,
    visible: r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none',
    checked: !!el.checked,
  };
}
"""
_FOCUS_JS = """
(sel) => { const el = document.querySelector(sel); if (!el) return false; el.focus(); return true; }
"""
_FILL_JS = """
(args) => {
  const [sel, val] = args;
  const el = document.querySelector(sel);
  if (!el) return 'missing';
  el.focus();
  if (el.isContentEditable) {
    el.textContent = val;
  } else if (el instanceof HTMLSelectElement) {
    el.value = val;
  } else {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value');
    if (setter && setter.set) setter.set.call(el, val); else el.value = val;
  }
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'ok';
}
"""
_SELECT_JS = """
(args) => {
  const [sel, wanted] = args;
  const el = document.querySelector(sel);
  if (!el) return 'missing';
  if (!(el instanceof HTMLSelectElement)) return 'not-select';
  const want = (wanted || '').trim();
  const opts = Array.from(el.options);
  const opt = opts.find(o => o.value === want) || opts.find(o => (o.label || o.textContent || '').trim() === want);
  if (!opt) return 'no-option';
  el.value = opt.value;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'ok';
}
"""
_KEYS: dict[str, tuple[str, str, int, str | None]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, None),
    "escape": ("Escape", "Escape", 27, None),
    "esc": ("Escape", "Escape", 27, None),
    "backspace": ("Backspace", "Backspace", 8, None),
    "delete": ("Delete", "Delete", 46, None),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, None),
    "arrowup": ("ArrowUp", "ArrowUp", 38, None),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, None),
    "arrowright": ("ArrowRight", "ArrowRight", 39, None),
    "home": ("Home", "Home", 36, None),
    "end": ("End", "End", 35, None),
    "pageup": ("PageUp", "PageUp", 33, None),
    "pagedown": ("PageDown", "PageDown", 34, None),
    "space": (" ", "Space", 32, " "),
    " ": (" ", "Space", 32, " "),
}


@dataclass(slots=True)
class DevToolsPage:
    """One isolated browser context + tab driven over a flat CDP session."""

    target_id: str
    context_id: str
    session_id: str
    allowed: list[str] = field(default_factory=list)
    url: str = "about:blank"
    title: str = ""
    generation: int = 0
    document_id: str = "doc-1"
    html: str = ""
    dom_hash: str = ""
    last_eval: Any = None
    _weblens_last_eval: Any = None
    blocked_navigation: str = ""
    # URL the current ``generation`` was issued for. ``url`` follows the live
    # frame (so policy checks see a redirect the moment Chromium commits it);
    # the generation only advances when ``observe`` sees it drifted, matching
    # BrowserEngine's ``_weblens_state["url"]`` rule.
    accounted_url: str = ""
    closed: bool = False


def _key_payload(key: str) -> tuple[str, str, int, str | None]:
    raw = str(key or "Enter")
    # ``raw.lower()`` keeps a bare space (" ") distinct from the stripped
    # words ("Space"); both resolve to the same key tuple.
    known = _KEYS.get(raw.lower()) or _KEYS.get(raw.strip().lower())
    if known is not None:
        return known
    if len(raw) == 1:
        upper = raw.upper()
        if upper.isalpha():
            code = f"Key{upper}"
        elif upper.isdigit():
            code = f"Digit{upper}"
        else:
            code = ""
        return raw, code, ord(upper) if len(upper) == 1 else 0, raw
    return raw, "", 0, None


class DevToolsEngine:
    """A real browser launched and driven by WebLens over the DevTools Protocol."""

    name = "devtools"

    def __init__(self, settings: Any):
        self.s = settings
        self.policy = DestinationPolicy(settings)
        self.headers = HeaderRotator(accept_language=settings.accept_language)
        self._visible = bool(getattr(settings, "browser_visible", False))
        self.adblock_enabled = bool(getattr(settings, "browser_adblock_enabled", True))
        self.adblock_cosmetic = bool(getattr(settings, "browser_adblock_cosmetic", True))
        self.adblocker = AdBlocker.from_settings(settings) if self.adblock_enabled else None
        self._adblock_metrics: dict[str, Any] = {
            "checked": 0,
            "blocked": 0,
            "sources": {},
            "blocked_hosts": {},
            "blocked_samples": [],
        }
        self._conn: CDPConnection | None = None
        self._proc: ChromiumProcess | None = None
        self._proxy: BrowserEgressProxy | None = None
        self._pages: dict[str, DevToolsPage] = {}
        self._targets: dict[str, DevToolsPage] = {}
        self._lock = asyncio.Lock()

    # --- capabilities / diagnostics -----------------------------------------

    def capabilities(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "engine": "devtools",
            "javascript": True,
            "rendered": True,
            "interactive": True,
            "screenshot": True,
            "pdf": True,
            "cookies": True,
            "evaluate": True,
            "playwright": False,
            "executable": str(self._proc.executable) if self._proc is not None else "",
            "network_isolation": "loopback egress proxy + Fetch policy interception + adblock",
        }

    def _record_adblock(self, url: str, source: str, *, blocked: bool) -> None:
        metrics = self._adblock_metrics
        metrics["checked"] = int(metrics.get("checked", 0)) + 1
        if not blocked:
            return
        metrics["blocked"] = int(metrics.get("blocked", 0)) + 1
        sources = metrics.setdefault("sources", {})
        key = source or "rule"
        sources[key] = int(sources.get(key, 0)) + 1
        try:
            host = str(urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        if host:
            hosts = metrics.setdefault("blocked_hosts", {})
            if host in hosts or len(hosts) < 500:
                hosts[host] = int(hosts.get(host, 0)) + 1
            samples = metrics.setdefault("blocked_samples", [])
            if len(samples) < 100:
                samples.append(redact_url(url)[:300])

    def adblock_metrics(self) -> dict[str, Any]:
        metrics = self._adblock_metrics
        return {
            "checked": int(metrics.get("checked", 0)),
            "blocked": int(metrics.get("blocked", 0)),
            "sources": dict(metrics.get("sources", {})),
            "blocked_hosts": dict(metrics.get("blocked_hosts", {})),
            "blocked_samples": list(metrics.get("blocked_samples", [])),
        }

    # --- process / connection lifecycle -------------------------------------

    def _require_conn(self) -> CDPConnection:
        conn = self._conn
        if conn is None or conn.closed:
            raise BrowserError("devtools browser connection is not open", code=None)
        return conn

    async def _ensure(self) -> CDPConnection:
        if self._conn is not None and not self._conn.closed:
            return self._conn
        async with self._lock:
            if self._conn is not None and not self._conn.closed:
                return self._conn
            explicit = str(getattr(self.s, "browser_executable", "") or "")
            executable = find_browser(explicit)
            if executable is None:
                raise BrowserError(
                    "no Chrome, Chromium or Edge binary found; install one, set WEBLENS_BROWSER_EXECUTABLE, "
                    "or use browser_backend='chromium' (Playwright) or 'native'",
                    code=None,
                )
            proxy = BrowserEgressProxy(self.s, self.policy)
            proxy_url = await proxy.start()
            self._proxy = proxy
            timeout_s = float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0)
            try:
                proc = await launch_chromium(
                    executable,
                    headless=not self._visible,
                    proxy=proxy_url,
                    window_size=(1366, 900),
                    temp_root=str(getattr(self.s, "browser_temp_dir", "") or "") or None,
                    startup_timeout=timeout_s + 15.0,
                )
                conn = await CDPConnection.connect(
                    proc.ws_url,
                    timeout=15.0,
                    command_timeout=max(30.0, timeout_s * 2.0 + 15.0),
                )
            except Exception:
                await self._stop_process()
                raise
            self._proc = proc
            self._conn = conn
            conn.add_handler("Fetch.requestPaused", self._on_request_paused)
            conn.add_handler("Target.targetCreated", self._on_target_created)
            conn.add_handler("Page.frameNavigated", self._on_frame_navigated)
            with contextlib.suppress(Exception):
                await conn.send("Target.setDiscoverTargets", {"discover": True})
            return conn

    async def _stop_process(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await self._conn.close()
            self._conn = None
        if self._proc is not None:
            with contextlib.suppress(Exception):
                await self._proc.stop()
            self._proc = None
        if self._proxy is not None:
            with contextlib.suppress(Exception):
                await self._proxy.close()
            self._proxy = None
        self._pages.clear()
        self._targets.clear()

    async def close(self) -> None:
        async with self._lock:
            await self._stop_process()

    # --- network boundary ----------------------------------------------------

    async def _on_target_created(self, params: dict[str, Any], _session_id: str) -> None:
        conn = self._conn
        if conn is None:
            return
        info = params.get("targetInfo")
        if not isinstance(info, dict):
            return
        target_id = str(info.get("targetId") or "")
        opener = str(info.get("openerId") or "")
        if target_id and opener and opener in self._targets and target_id not in self._targets:
            # A popup/new tab opened by session script is not part of the
            # session: do not let it inherit cookies and browse unobserved.
            with contextlib.suppress(Exception):
                await conn.send("Target.closeTarget", {"targetId": target_id})

    async def _on_frame_navigated(self, params: dict[str, Any], session_id: str) -> None:
        """Track the document URL as soon as Chromium commits it.

        Subresource interception runs before ``navigate`` returns, so policy
        decisions (ad-block ``$domain=`` options) need the new URL, not the
        previous page's. Generations are not advanced here: ``observe`` owns
        that rule through ``accounted_url``.
        """
        page = self._pages.get(session_id)
        if page is None:
            return
        frame = params.get("frame")
        if isinstance(frame, dict) and not frame.get("parentId"):
            new_url = str(frame.get("url") or "")
            if new_url:
                page.url = new_url

    async def _on_request_paused(self, params: dict[str, Any], session_id: str) -> None:
        conn = self._conn
        if conn is None:
            return
        request_id = str(params.get("requestId") or "")
        if not request_id:
            return
        request = params.get("request")
        request_url = str(request.get("url") or "") if isinstance(request, dict) else ""
        cdp_type = str(params.get("resourceType") or "")
        allowed = False
        try:
            allowed = self._request_allowed(request_url, cdp_type, session_id)
        except Exception:
            allowed = False
        if not allowed and cdp_type.strip().lower() == "document":
            page = self._pages.get(session_id)
            if page is not None:
                # Remember *which* main-frame request was refused so a blocked
                # redirect can be reported as a domain violation, not as an
                # opaque "net::ERR_BLOCKED_BY_CLIENT".
                page.blocked_navigation = request_url
        with contextlib.suppress(Exception):
            if allowed:
                await conn.send("Fetch.continueRequest", {"requestId": request_id}, session_id=session_id)
            else:
                await conn.send(
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                    session_id=session_id,
                )

    def _request_allowed(self, url: str, cdp_type: str, session_id: str) -> bool:
        page = self._pages.get(session_id)
        if page is None:
            return False
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or parts.username or parts.password:
            return False
        self.policy.check_hostname(parts.hostname or "")
        self.policy.check_port(parts.port or (443 if parts.scheme == "https" else 80))
        # The allowlist is a network boundary, not advice: a click, form post
        # or script redirect never reaches the runtime before it is requested.
        if not host_allowed(parts.hostname or "", page.allowed):
            return False
        resource_type = _CDP_RESOURCE_TYPES.get(cdp_type.strip().lower(), "other")
        if resource_type in _STATIC_TYPES:
            return False
        blocker = self.adblocker
        if blocker is not None:
            match = blocker.match_url(url, resource_type=resource_type, page_url=page.url)
            self._record_adblock(url, match.source, blocked=match.blocked)
            if match.blocked:
                return False
        return True

    # --- page lifecycle ------------------------------------------------------

    async def new_page(self, *, allowed_domains: list[str] | None = None) -> DevToolsPage:
        conn = await self._ensure()
        context = await conn.send("Target.createBrowserContext", {"disposeOnDetach": False})
        context_id = str(context.get("browserContextId") or "")
        target = await conn.send(
            "Target.createTarget",
            {"url": "about:blank", "browserContextId": context_id},
        )
        target_id = str(target.get("targetId") or "")
        try:
            attached = await conn.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            session_id = str(attached.get("sessionId") or "")
            if not context_id or not target_id or not session_id:
                raise BrowserError("browser refused to create an isolated page", code=None)
            page = DevToolsPage(
                target_id=target_id,
                context_id=context_id,
                session_id=session_id,
                allowed=list(allowed_domains or []),
            )
            page.accounted_url = page.url
            self._pages[session_id] = page
            self._targets[target_id] = page
            await conn.send("Page.enable", session_id=session_id)
            await conn.send("Runtime.enable", session_id=session_id)
            with contextlib.suppress(Exception):
                await conn.send("Network.enable", session_id=session_id)
            with contextlib.suppress(Exception):
                await conn.send(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 1366, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                    session_id=session_id,
                )
            await self._apply_identity(conn, page)
            with contextlib.suppress(Exception):
                await conn.send(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {"source": _STEALTH_INIT},
                    session_id=session_id,
                )
            if self.adblock_enabled and self.adblock_cosmetic and self.adblocker is not None:
                with contextlib.suppress(Exception):
                    generic_css = self.adblocker.generic_cosmetic_css()
                    skip_rules = self.adblocker.generic_cosmetic_skip_rules()
                    source = (
                        cosmetic_init_script(generic_css, skip_rules=skip_rules)
                        if generic_css is not None
                        else cosmetic_init_script(skip_rules=skip_rules)
                    )
                    await conn.send(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": source},
                        session_id=session_id,
                    )
            # Interception must be armed before the first navigation.
            await conn.send(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                session_id=session_id,
            )
            return page
        except Exception:
            with contextlib.suppress(Exception):
                await conn.send("Target.closeTarget", {"targetId": target_id})
            with contextlib.suppress(Exception):
                await conn.send("Target.disposeBrowserContext", {"browserContextId": context_id})
            raise

    async def _apply_identity(self, conn: CDPConnection, page: DevToolsPage) -> None:
        kwargs = self.headers.browser_context_kwargs("default", locale="en-US")
        extra = kwargs.get("extra_http_headers")
        headers = {str(k): str(v) for k, v in extra.items()} if isinstance(extra, dict) else {}
        platform = str(headers.get("sec-ch-ua-platform") or "").strip('"') or "Windows"
        user_agent = str(kwargs.get("user_agent") or "")
        if user_agent:
            with contextlib.suppress(Exception):
                await conn.send(
                    "Emulation.setUserAgentOverride",
                    {
                        "userAgent": user_agent,
                        "acceptLanguage": str(kwargs.get("locale") or "en-US"),
                        "platform": _NAV_PLATFORMS.get(platform, platform),
                    },
                    session_id=page.session_id,
                )
        if headers:
            with contextlib.suppress(Exception):
                await conn.send(
                    "Network.setExtraHTTPHeaders",
                    {"headers": headers},
                    session_id=page.session_id,
                )

    async def close_page(self, page: DevToolsPage) -> None:
        conn = self._conn
        self._pages.pop(page.session_id, None)
        self._targets.pop(page.target_id, None)
        page.closed = True
        if conn is not None and not conn.closed:
            with contextlib.suppress(Exception):
                await conn.send("Target.closeTarget", {"targetId": page.target_id})
            with contextlib.suppress(Exception):
                await conn.send("Target.disposeBrowserContext", {"browserContextId": page.context_id})

    async def reveal(self, page: DevToolsPage) -> bool:
        if not self._visible or self._conn is None or self._conn.closed:
            return False
        try:
            await self._conn.send("Target.activateTarget", {"targetId": page.target_id})
            return True
        except Exception:
            return False

    # --- page evaluation helpers ---------------------------------------------

    async def _evaluate(self, page: DevToolsPage, expression: str, *, await_promise: bool = False) -> Any:
        conn = self._require_conn()
        response = await conn.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
            session_id=page.session_id,
        )
        details = response.get("exceptionDetails")
        if isinstance(details, dict):
            text = str(details.get("text") or "JavaScript evaluation failed")
            raise BrowserError(f"page script failed: {text[:200]}", code=None)
        result = response.get("result")
        if isinstance(result, dict):
            if result.get("subtype") == "error":
                raise BrowserError(str(result.get("description") or "page script error")[:200], code=None)
            return result.get("value")
        return None

    async def _current_url(self, page: DevToolsPage) -> str:
        try:
            value = await self._evaluate(page, "location.href")
        except Exception:
            return page.url
        return str(value) if isinstance(value, str) and value else page.url

    def _arm_load(self, page: DevToolsPage) -> tuple[asyncio.Future[None], Callable[[], None]]:
        conn = self._require_conn()
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def _on_load(_params: dict[str, Any], sid: str) -> None:
            if sid == page.session_id and not future.done():
                future.set_result(None)

        return future, conn.add_handler("Page.loadEventFired", _on_load)

    def _blocked_navigation_error(self, page: DevToolsPage, blocked_url: str) -> BrowserError:
        """Turn a refused main-frame request into the right governed error."""
        host = ""
        try:
            host = urlsplit(blocked_url).hostname or ""
        except ValueError:
            host = ""
        if host and not host_allowed(host, page.allowed):
            return BrowserDomainBlocked(
                f"navigation was redirected to {host!r}, outside this session's allowlist",
                code=None,
            )
        return BrowserError(
            f"navigation was blocked by the browser policy: {redact_url(blocked_url)}",
            code=None,
        )

    async def _await_navigation(self, page: DevToolsPage, url: str) -> dict[str, Any]:
        conn = self._require_conn()
        timeout_s = float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0)
        future, remove = self._arm_load(page)
        try:
            result = await conn.send("Page.navigate", {"url": url}, session_id=page.session_id, timeout=timeout_s)
            error_text = str(result.get("errorText") or "")
            if error_text:
                blocked = page.blocked_navigation
                if blocked:
                    raise self._blocked_navigation_error(page, blocked)
                raise BrowserError(f"navigation failed: {error_text}", code=None)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(future, timeout_s + 2.0)
            return result
        finally:
            remove()

    async def navigate(self, page: DevToolsPage, url: str) -> None:
        self.policy.check_url(url)
        await self._ensure()
        page.blocked_navigation = ""
        # Subresources of the new document arrive before the load event; give
        # interception the document URL they belong to right away.
        page.url = url
        await self._await_navigation(page, url)
        landed = await self._current_url(page)
        if landed:
            page.url = landed
        page.accounted_url = page.url
        page.generation += 1
        page.document_id = f"doc-{page.generation}"
        await self._apply_site_cosmetic(page, page.url)
        await self._settle(page)
        if page.blocked_navigation:
            # Chromium committed its own error page after the redirect hop was
            # refused; there is no session document to read.
            blocked = page.blocked_navigation
            page.blocked_navigation = ""
            raise self._blocked_navigation_error(page, blocked)
        offender = fatal_redirect(url, page.url, page.allowed)
        if offender is not None:
            raise BrowserDomainBlocked(
                f"navigation was redirected to {offender!r}, outside this session's allowlist",
                code=None,
            )

    async def _settle(self, page: DevToolsPage) -> None:
        timeout_s = float(getattr(self.s, "browser_settle_timeout_s", 2.5) or 0.0)
        if timeout_s <= 0:
            return
        deadline = time.monotonic() + timeout_s
        last: tuple[Any, ...] | None = None
        stable = 0
        while time.monotonic() < deadline:
            probe: Any = None
            with contextlib.suppress(Exception):
                probe = await self._evaluate(page, _SETTLE_PROBE_JS)
            if not isinstance(probe, (list, tuple)):
                await asyncio.sleep(0.1)
                return
            current = tuple(probe)
            busy = bool(current[2]) if len(current) > 2 else False
            loading = str(current[0] or "") == "loading" if current else False
            if loading:
                stable = 0
            elif current == last and not busy:
                stable += 1
                if stable >= 2:
                    return
            else:
                stable = 0
                last = current
            await asyncio.sleep(0.12)

    async def _apply_site_cosmetic(self, page: DevToolsPage, url: str) -> None:
        if not (self.adblock_enabled and self.adblock_cosmetic) or self.adblocker is None:
            return
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            return
        css = self.adblocker.cosmetic_css_for(host)
        if not css:
            return
        with contextlib.suppress(Exception):
            await self._evaluate(page, site_cosmetic_script(css))

    # --- observation / extraction -------------------------------------------

    async def _wait_document_ready(self, page: DevToolsPage) -> None:
        """Wait until the current document is parsed enough to read.

        Click, form submit and script redirects navigate without going through
        ``navigate``, so ``observe``/``extract`` can run while Chrome is still
        committing or parsing the new document. On slower machines that read a
        half-built DOM (empty title and text). Wait for ``interactive`` or
        ``complete`` (bounded by the navigation timeout) while the execution
        context is being replaced.
        """
        conn = self._conn
        if conn is None or conn.closed:
            return
        timeout_s = min(max(float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0), 1.0), 10.0)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                state = await self._evaluate(page, "document.readyState")
            except Exception:
                # The old context was destroyed or the new one is not ready yet.
                if conn.closed:
                    return
                await asyncio.sleep(0.05)
                continue
            if not isinstance(state, str) or state in ("interactive", "complete"):
                return
            await asyncio.sleep(0.05)

    async def content(self, page: DevToolsPage) -> str:
        try:
            html = await self._evaluate(page, "document.documentElement ? document.documentElement.outerHTML : ''")
        except Exception:
            return page.html
        text = html if isinstance(html, str) else ""
        if text:
            page.html = text
        return text

    async def _capture_document(self, page: DevToolsPage) -> tuple[str, str, str] | None:
        """Read ``(url, html, title)`` from one in-page evaluation.

        Polls while the document is still loading or its execution context is
        being swapped, so a navigation that commits between two CDP calls can
        never be observed as an empty page. Returns ``None`` when the transport
        cannot answer the combined probe (no connection, or a fake connection
        in unit tests) so callers keep the ``page.html`` fallback.
        """
        conn = self._conn
        if conn is None or conn.closed:
            return None
        timeout_s = min(max(float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0), 1.0), 10.0)
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                value = await self._evaluate(page, _READ_DOCUMENT_JS)
            except Exception:
                if conn.closed:
                    return None
            else:
                if not isinstance(value, (list, tuple)) or len(value) < 4:
                    return None
                url = str(value[0] or "")
                state = value[1]
                html = str(value[2] or "")
                title = str(value[3] or "")
                if state in ("interactive", "complete") and html:
                    return url, html, title
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    async def _sync_document(self, page: DevToolsPage) -> tuple[str, str, tuple[str, str, str] | None]:
        """Capture the live document and reconcile generation accounting.

        Returns ``(html, live_title, live_read)``. Shared by ``observe`` and
        the lightweight ``observe_document`` probe so both advance document
        identity, settle and apply cosmetic rules identically.
        """
        html = ""
        live_title = ""
        read = await self._capture_document(page)
        if read is None:
            # No live document read (no connection, or a fake transport in unit
            # tests): keep the rules driven by ``page.html`` and ``_current_url``.
            await self._wait_document_ready(page)
            current_url = await self._current_url(page)
            if current_url and current_url != (page.accounted_url or page.url):
                page.url = current_url
                page.accounted_url = current_url
                page.generation += 1
                page.document_id = f"doc-{page.generation}"
                await self._wait_document_ready(page)
                await self._apply_site_cosmetic(page, current_url)
                await self._settle(page)
                await self._wait_document_ready(page)
            with contextlib.suppress(Exception):
                html = await self.content(page)
        else:
            deadline = time.monotonic() + min(max(float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0), 1.0), 10.0)
            live_url, html, live_title = read
            while True:
                target = live_url or page.url
                if live_url and page.url and page.url != live_url and page.url != page.accounted_url:
                    # A navigation committed right after the snapshot was taken:
                    # the live frame already points at an unaccounted newer
                    # document, so wait for it and read that one instead of
                    # returning the old page under the new URL.
                    target = page.url
                if not target or target == (page.accounted_url or page.url):
                    break
                # A click, form post or script redirect moved the document
                # without going through ``navigate``. Advance the generation so
                # every action prepared against the previous page is rejected
                # as stale, settle the document we actually landed on, and read
                # it again in case yet another navigation committed meanwhile.
                page.url = target
                page.accounted_url = target
                page.generation += 1
                page.document_id = f"doc-{page.generation}"
                await self._apply_site_cosmetic(page, target)
                await self._settle(page)
                fresh = await self._capture_document(page)
                if fresh is None:
                    break
                fresh_url, html, live_title = fresh
                if not fresh_url or fresh_url == target:
                    if fresh_url:
                        page.url = fresh_url
                    break
                if time.monotonic() >= deadline:
                    page.url = fresh_url
                    page.accounted_url = fresh_url
                    break
                live_url = fresh_url
        return html, live_title, read

    async def observe(self, page: DevToolsPage, *, max_chars: int = 8000) -> PageObservation:
        from ..agent_browser.snapshot import build_snapshot

        html, live_title, read = await self._sync_document(page)
        snap = build_snapshot(html, page.url, max_tokens=max(200, max_chars // 4), rendered=True)
        title = str(snap.title or "") or live_title
        if not title and read is None:
            with contextlib.suppress(Exception):
                raw_title = await self._evaluate(page, "document.title")
                title = str(raw_title or "")
        text = (snap.text or "")[:max_chars]
        challenge = detect_challenge(text, page.url, title) or bool(
            getattr(engine_module, "_detect_challenge_in_html", lambda _html: False)(html)
        )
        vendor = ""
        if challenge:
            limit = int(getattr(engine_module, "_HTML_CHALLENGE_SCAN_LIMIT", 200_000))
            haystack = f"{page.url}\n{title}\n{text}\n{html[:limit]}".lower()
            vendor_fn = getattr(engine_module, "_vendor_from_haystack", None)
            vendor = str(vendor_fn(haystack)) if callable(vendor_fn) else ""
            if not vendor or vendor == "generic":
                vendor = classify_challenge_vendor(text, page.url, title) or vendor or "generic"
        digest_fn = getattr(engine_module, "_digest", None)
        dom_hash = str(digest_fn(html)) if callable(digest_fn) else ""
        page.title = title
        page.html = html or page.html
        page.dom_hash = dom_hash
        return PageObservation(
            url=page.url,
            title=title,
            text=text,
            elements=[e.model_dump() for e in snap.elements],
            document_id=page.document_id,
            generation=page.generation,
            dom_hash=dom_hash,
            challenge=challenge,
            challenge_vendor=vendor,
            warnings=list(snap.warnings),
            rendered=True,
        )

    async def observe_document(self, page: DevToolsPage, *, max_chars: int = 8000) -> PageObservation:
        """Document-only observation for read-only scrape views.

        Same live capture and accounting as ``observe`` but skips the reader
        text and element snapshot those views never consume. Any challenge
        marker falls back to the exact full ``observe``.
        """
        from ..agent_browser.snapshot import document_title

        html, live_title, read = await self._sync_document(page)
        title = document_title(html) or live_title
        if not title and read is None:
            with contextlib.suppress(Exception):
                raw_title = await self._evaluate(page, "document.title")
                title = str(raw_title or "")
        if engine_module._may_be_challenge(html, page.url, title):
            return await self.observe(page, max_chars=max_chars)
        digest_fn = getattr(engine_module, "_digest", None)
        dom_hash = str(digest_fn(html)) if callable(digest_fn) else ""
        page.title = title
        page.html = html or page.html
        page.dom_hash = dom_hash
        return PageObservation(
            url=page.url,
            title=title,
            text="",
            elements=[],
            document_id=page.document_id,
            generation=page.generation,
            dom_hash=dom_hash,
            challenge=False,
            challenge_vendor="",
            warnings=[],
            rendered=True,
        )

    async def extract(self, page: DevToolsPage, schema: dict[str, Any], *, base_url: str = "") -> dict[str, Any]:
        read = await self._capture_document(page)
        if read is not None and read[1]:
            live_url, html_text, _title = read
            page.html = html_text
            base_url = base_url or live_url
        else:
            await self._wait_document_ready(page)
            html_text = await self.content(page)
        return extract_from_html(html_text, schema, base_url=base_url or page.url)

    # --- optional capabilities ------------------------------------------------

    async def screenshot(self, page: DevToolsPage) -> bytes | None:
        conn = self._conn
        if conn is None or conn.closed:
            return None
        try:
            result = await conn.send("Page.captureScreenshot", {"format": "png"}, session_id=page.session_id)
            raw = result.get("data")
            return base64.b64decode(raw) if isinstance(raw, str) and raw else None
        except Exception:
            return None

    async def pdf(self, page: DevToolsPage) -> bytes | None:
        conn = self._conn
        if conn is None or conn.closed or self._visible:
            return None
        try:
            result = await conn.send(
                "Page.printToPDF",
                {"format": "A4", "printBackground": False},
                session_id=page.session_id,
            )
            raw = result.get("data")
            return base64.b64decode(raw) if isinstance(raw, str) and raw else None
        except Exception:
            return None

    async def cookies(self, page: DevToolsPage) -> list[dict[str, Any]]:
        conn = self._conn
        if conn is None or conn.closed:
            return []
        try:
            result = await conn.send("Network.getCookies", {}, session_id=page.session_id)
            raw = result.get("cookies")
            return [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
        except Exception:
            return []

    # --- actions ---------------------------------------------------------------

    async def act(self, page: DevToolsPage, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        if kind is ActionKind.NAVIGATE:
            await self.navigate(page, value or node)
            return
        if kind in {ActionKind.READ, ActionKind.EXTRACT, ActionKind.SCREENSHOT}:
            return
        if kind is ActionKind.EVALUATE:
            # The runtime gates this behind an explicit opt-in setting *and* an
            # approval ticket before the call reaches the engine.
            result = await self._evaluate(page, value or "undefined", await_promise=True)
            with contextlib.suppress(Exception):
                page._weblens_last_eval = result
                page.last_eval = result
            return
        if kind is ActionKind.WAIT:
            await asyncio.sleep(self._wait_ms(value) / 1000.0)
            return
        if kind is ActionKind.SCROLL:
            conn = self._require_conn()
            await conn.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": 200, "y": 300, "deltaX": 0, "deltaY": scroll_pixels(value)},
                session_id=page.session_id,
            )
            return
        if kind is ActionKind.BACK:
            await self._history(page, back=True)
            return
        if kind is ActionKind.FORWARD:
            await self._history(page, back=False)
            return
        if kind is ActionKind.RELOAD:
            await self._reload(page)
            return
        if kind not in {
            ActionKind.CLICK,
            ActionKind.TYPE,
            ActionKind.PRESS,
            ActionKind.SUBMIT,
            ActionKind.SELECT,
            ActionKind.CHECK,
            ActionKind.HOVER,
        }:
            raise ValueError(f"unsupported action: {kind}")  # pragma: no cover - ActionKind is exhaustive
        target = await self._resolve_target(page, node)
        if kind is ActionKind.CLICK:
            box = await self._require_box(page, target)
            await self._after_action(page, lambda: self._click_at(page, box))
            await self._enforce_landing(page)
        elif kind is ActionKind.HOVER:
            box = await self._require_box(page, target)
            conn = self._require_conn()
            await conn.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": float(box["x"]), "y": float(box["y"])},
                session_id=page.session_id,
            )
        elif kind is ActionKind.TYPE:
            outcome = await self._evaluate(page, f"({_FILL_JS})({json.dumps([target, value])})")
            if outcome == "missing":
                raise BrowserStaleElement(
                    f"element {node or target!r} is not present in the current document; observe again",
                    code=None,
                )
        elif kind in {ActionKind.PRESS, ActionKind.SUBMIT}:
            focused = await self._evaluate(page, f"({_FOCUS_JS})({json.dumps(target)})")
            if not focused:
                raise BrowserStaleElement(
                    f"element {node or target!r} is not present in the current document; observe again",
                    code=None,
                )
            key = "Enter" if kind is ActionKind.SUBMIT else (value or "Enter")
            await self._after_action(page, lambda: self._press_key(page, key))
            await self._enforce_landing(page)
        elif kind is ActionKind.SELECT:
            outcome = await self._evaluate(page, f"({_SELECT_JS})({json.dumps([target, value])})")
            if outcome == "missing":
                raise BrowserStaleElement(
                    f"element {node or target!r} is not present in the current document; observe again",
                    code=None,
                )
            if outcome == "no-option":
                raise BrowserError(f"no select option matches {value!r}", code=None)
            if outcome == "not-select":
                raise BrowserError("target element is not a <select>", code=None)
        elif kind is ActionKind.CHECK:
            box = await self._require_box(page, target)
            desired = str(value or "").strip().lower() not in {"false", "0", "no", "off", "uncheck"}
            if bool(box.get("checked")) != desired:
                await self._after_action(page, lambda: self._click_at(page, box))
            await self._enforce_landing(page)

    @staticmethod
    def _wait_ms(value: str) -> int:
        try:
            return max(0, min(int(str(value or "1000").strip()), 10000))
        except (TypeError, ValueError):
            return 1000

    async def _element_box(self, page: DevToolsPage, selector: str) -> dict[str, Any] | None:
        try:
            value = await self._evaluate(page, f"({_ELEMENT_BOX_JS})({json.dumps(selector)})")
        except Exception:
            return None
        return value if isinstance(value, dict) else None

    async def _require_box(self, page: DevToolsPage, selector: str) -> dict[str, Any]:
        box = await self._element_box(page, selector)
        if box is None:
            raise BrowserStaleElement(
                f"element {selector!r} is not present in the current document; observe again before acting",
                code=None,
            )
        if not box.get("visible"):
            raise BrowserError(f"element {selector!r} is not visible", code=None)
        if box.get("disabled"):
            raise BrowserError(f"element {selector!r} is disabled", code=None)
        return box

    async def _click_at(self, page: DevToolsPage, box: dict[str, Any]) -> None:
        conn = self._require_conn()
        x, y = float(box["x"]), float(box["y"])
        session_id = page.session_id
        await conn.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session_id=session_id)
        await conn.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
            session_id=session_id,
        )
        await conn.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
            session_id=session_id,
        )

    async def _press_key(self, page: DevToolsPage, key: str) -> None:
        conn = self._require_conn()
        key_name, code, vk, text = _key_payload(key)
        session_id = page.session_id
        down: dict[str, Any] = {
            "type": "keyDown" if text else "rawKeyDown",
            "key": key_name,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
        }
        if text:
            down["text"] = text
        await conn.send("Input.dispatchKeyEvent", down, session_id=session_id)
        await conn.send(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key_name,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
            session_id=session_id,
        )

    def _arm_navigation_start(self, page: DevToolsPage) -> tuple[asyncio.Future[None], Callable[[], None]]:
        """Resolve when the renderer requests or starts a main-frame navigation.

        Link clicks, form submits and script redirects navigate without going
        through ``navigate``. Watching the request event lets ``_after_action``
        wait for the new document instead of guessing with a fixed sleep.
        """
        conn = self._require_conn()
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def _on_start(params: dict[str, Any], sid: str) -> None:
            if sid != page.session_id or future.done():
                return
            frame_id = str(params.get("frameId") or "")
            if frame_id and frame_id != page.target_id:
                return
            future.set_result(None)

        removers = [
            conn.add_handler("Page.frameRequestedNavigation", _on_start),
            conn.add_handler("Page.frameStartedLoading", _on_start),
        ]

        def _remove() -> None:
            for remove in removers:
                with contextlib.suppress(Exception):
                    remove()

        return future, _remove

    async def _after_action(self, page: DevToolsPage, action: Callable[[], Awaitable[Any]]) -> None:
        """Run one input action, then wait for any navigation it starts.

        An in-page action (most clicks) costs only a grace window
        (``_ACTION_NAV_GRACE_S``) that wakes immediately when the renderer
        requests a navigation. Once a navigation starts, wait for Chromium's
        load event (bounded by the browser timeout) so the next ``observe``
        never reads a half-committed document.
        """
        self._require_conn()
        timeout_s = min(max(float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0), 1.0), 10.0)
        load_future, remove_load = self._arm_load(page)
        start_future, remove_start = self._arm_navigation_start(page)
        previous_url = page.url
        try:
            await action()
            deadline = time.monotonic() + timeout_s
            started = False
            commit_deadline = 0.0
            while time.monotonic() < deadline:
                if load_future.done():
                    break
                if not started:
                    state: Any = None
                    if not start_future.done():
                        try:
                            state = await self._evaluate(page, "document.readyState")
                        except Exception:
                            state = "loading"
                    if start_future.done() or state == "loading":
                        started = True
                        # Give a requested navigation time to commit before
                        # treating a still-complete document as the landing.
                        commit_deadline = time.monotonic() + 2.0
                    else:
                        # Nothing in flight yet: give a click/form/script
                        # navigation time to request itself, waking on the event.
                        await asyncio.wait(
                            {load_future, start_future},
                            timeout=_ACTION_NAV_GRACE_S,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if load_future.done():
                            break
                        if start_future.done() or await self._current_url(page) != previous_url:
                            started = True
                            commit_deadline = time.monotonic() + 2.0
                            continue
                        break
                # A navigation is under way: wait for its load event, or stop
                # once the new document is complete and the commit window passed.
                await asyncio.wait({load_future}, timeout=0.1)
                if load_future.done():
                    break
                try:
                    state = await self._evaluate(page, "document.readyState")
                except Exception:
                    state = "loading"
                if state == "complete" and time.monotonic() >= commit_deadline:
                    # Same-document or refused navigation: no load event is
                    # coming. Let a late one land, then stop waiting.
                    await asyncio.wait({load_future}, timeout=0.2)
                    break
        finally:
            remove_load()
            remove_start()

    async def _enforce_landing(self, page: DevToolsPage) -> None:
        current = await self._current_url(page)
        offender = fatal_redirect(page.url, current, page.allowed)
        if offender is not None:
            raise BrowserDomainBlocked(
                f"action navigated to {offender!r}, outside this session's allowlist",
                code=None,
            )

    async def _history(self, page: DevToolsPage, *, back: bool) -> None:
        conn = self._require_conn()
        history = await conn.send("Page.getNavigationHistory", {}, session_id=page.session_id)
        entries = history.get("entries") or []
        index = int(history.get("currentIndex") or 0)
        target_index = index - 1 if back else index + 1
        if 0 <= target_index < len(entries):
            entry = entries[target_index]
            entry_id = entry.get("id") if isinstance(entry, dict) else None
            if entry_id is not None:
                future, remove = self._arm_load(page)
                try:
                    await conn.send(
                        "Page.navigateToHistoryEntry",
                        {"entryId": int(entry_id)},
                        session_id=page.session_id,
                    )
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(future, float(getattr(self.s, "browser_timeout_s", 20.0)) + 2.0)
                finally:
                    remove()
        await self._enforce_landing(page)

    async def _reload(self, page: DevToolsPage) -> None:
        conn = self._require_conn()
        future, remove = self._arm_load(page)
        try:
            await conn.send("Page.reload", {}, session_id=page.session_id)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(future, float(getattr(self.s, "browser_timeout_s", 20.0)) + 2.0)
        finally:
            remove()
        await self._enforce_landing(page)

    async def _resolve_target(self, page: DevToolsPage, node: str) -> str:
        """Map a snapshot ref (``e3``) to its CSS selector using the live page."""
        if re.fullmatch(r"e\d+", (node or "").strip()) is None:
            return node
        try:
            observation = await self.observe(page, max_chars=int(getattr(self.s, "browser_max_text_chars", 8000)))
        except Exception:
            return node
        resolved = resolve_node(node, observation.elements)
        if resolved == node:
            raise BrowserStaleElement(
                f"element ref {node!r} is not present in the current document; observe again before acting",
                code=None,
            )
        return resolved
