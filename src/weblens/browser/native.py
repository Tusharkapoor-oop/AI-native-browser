"""WebLens' own static browsing engine (``weblens-native``).

This is the WebLens-owned engine path: a pure HTTP + lxml reader that needs no
Playwright, no Chromium and no JavaScript. It exists for the large class of
agent tasks that only read a page - search results, documentation, articles,
listings, tables - where a 100 MB browser launch is wasted work.

It is a first-class :class:`BrowserAdapter`, so every governance rule in
:class:`BrowserRuntime` still applies unchanged: leases, per-session
allowlists, SSRF destination policy, the ad/tracker filter, step budgets,
secret redaction, prompt-injection flags, challenge detection and the
``blocked`` (never bypassed) verdict.

What it deliberately does not do:

* **No JavaScript.** The page is read as the server sent it. Script-rendered
  apps come back as their shell; ``observe`` reports ``rendered=false``, warns
  ``static_shell`` when the text looks like an empty app shell, and the agent
  can switch to the Chromium or CDP engine instead of guessing. There is no
  automatic escalation between backends: ``WEBLENS_BROWSER_BACKEND`` picks one.
* **No interactive form effects.** ``click`` follows a literal link target;
  ``type``/``press``/``submit``/``select``/``check``/``evaluate`` are refused
  with a typed error because there is no DOM to type into. Nothing is faked.
* **No screenshots or PDFs.** There is no renderer, so those methods are absent
  and the runtime returns "unsupported" rather than an empty image.

Network safety is the same as the rest of WebLens: the httpx transport's
network backend is :class:`SafeNetworkBackend`, so the TCP connection goes to
the policy-validated IP (DNS rebinding is checked at connect time), and every
redirect hop is re-checked against the destination policy *and* the session
allowlist before the next request is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from ..config import Settings
from ..errors import BlockedURLError, BrowserActionRejected, BrowserDomainBlocked, ErrCode, FetchError
from ..net.ssrf import DestinationPolicy, SafeNetworkBackend
from .adblock import AdBlocker
from .engine import (
    _HTML_CHALLENGE_SCAN_LIMIT,
    ActionKind,
    PageObservation,
    _detect_challenge_in_html,
    _may_be_challenge,
    classify_challenge_vendor,
    detect_challenge,
    host_allowed,
)
from .extract import extract_from_html
from .redaction import redact_url

__all__ = ["NativeEngine", "NativePage"]

_MAX_REDIRECTS = 5
_MAX_BODY_BYTES = 2_000_000
_TEXTUAL_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/xml",
    "application/xml",
    "application/json",
    "application/ld+json",
)


@dataclass(slots=True)
class NativePage:
    """In-memory document fetched by :class:`NativeEngine`."""

    url: str = "about:blank"
    title: str = ""
    status: int = 0
    html: str = ""
    content_type: str = ""
    document_id: str = "doc-1"
    generation: int = 0
    allowed_domains: list[str] = field(default_factory=list)
    history: list[str] = field(default_factory=list)
    forward: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False

    def __repr__(self) -> str:
        return f"NativePage(url={redact_url(self.url)!r}, status={self.status})"


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def _decode_body(body: bytes, declared: str | None) -> str:
    candidates: list[str] = []
    if declared:
        candidates.append(declared)
    candidates.extend(["utf-8", "windows-1252"])
    for encoding in candidates:
        try:
            return body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


class NativeEngine:
    """SSRF-safe static reader implementing :class:`BrowserAdapter`."""

    name = "weblens-native"

    def __init__(self, settings: Settings):
        self.s = settings
        self.policy = DestinationPolicy(settings)
        self.adblock_enabled = bool(getattr(settings, "browser_adblock_enabled", True))
        self.adblocker = AdBlocker.from_settings(settings) if self.adblock_enabled else None
        self._adblock_metrics: dict[str, Any] = {
            "checked": 0,
            "blocked": 0,
            "sources": {},
            "blocked_hosts": {},
            "blocked_samples": [],
        }
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        # Building an observation parses the document and runs the readability
        # extractor (~15 ms small page, ~150 ms large page). A static document
        # cannot change between reads, so repeated views reuse it keyed by the
        # exact document identity (generation, URL, HTML digest, text budget).
        # Callers get a deep copy because the runtime annotates observations in
        # place (injection flags, URL/element redaction).
        self._observe_cache: OrderedDict[tuple[Any, ...], PageObservation] = OrderedDict()

    # -- capability reporting --------------------------------------------------

    def capabilities(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "engine": "native",
            "javascript": False,
            "rendered": False,
            "interactive": False,
            "screenshot": False,
            "pdf": False,
            "cookies": False,
            "evaluate": False,
            "network_isolation": "DestinationPolicy + SafeNetworkBackend",
        }

    # -- transport -------------------------------------------------------------

    async def _http(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._lock:
            if self._client is not None:
                return self._client
            timeout = float(getattr(self.s, "browser_timeout_s", 20.0) or 20.0)
            transport = httpx.AsyncHTTPTransport(http2=False, retries=0)
            client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(timeout),
                transport=transport,
                trust_env=False,
            )
            # Same connect-time guard as SafeFetcher: the socket is opened to
            # the policy-validated IP, never to a re-resolved hostname.
            if hasattr(client._transport, "_pool"):
                client._transport._pool._network_backend = SafeNetworkBackend(self.policy)  # type: ignore[attr-defined]
            self._client = client
            return client

    def _request_headers(self) -> dict[str, str]:
        return {
            "User-Agent": str(getattr(self.s, "user_agent", "") or "WebLens"),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Language": str(getattr(self.s, "accept_language", "en-US,en;q=0.9") or "en-US,en;q=0.9"),
        }

    def _record_adblock(self, url: str, source: str, *, blocked: bool) -> None:
        metrics = self._adblock_metrics
        metrics["checked"] = int(metrics.get("checked", 0)) + 1
        if not blocked:
            return
        metrics["blocked"] = int(metrics.get("blocked", 0)) + 1
        sources = metrics.setdefault("sources", {})
        sources[source or "rule"] = int(sources.get(source or "rule", 0)) + 1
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

    def _check_hop(self, url: str, allowed: list[str], *, page_url: str = "") -> None:
        """Validate one request target: scheme, userinfo, SSRF policy, allowlist."""
        try:
            parts = urlsplit(url)
        except ValueError as exc:
            raise BlockedURLError(f"invalid URL: {exc}") from exc
        if parts.scheme not in {"http", "https"}:
            raise BlockedURLError(f"unsupported scheme: {parts.scheme}")
        if parts.username or parts.password or "@" in (parts.netloc or ""):
            raise BlockedURLError("credentials-in-URL is not permitted")
        if "\\" in url:
            raise BlockedURLError("backslashes are not permitted in a URL")
        host = parts.hostname or ""
        self.policy.check_url(url)
        if not host_allowed(host, allowed):
            raise BrowserDomainBlocked(
                f"request to {host!r} is outside this session's allowlist",
                code=None,
            )
        if self.adblocker is not None:
            match = self.adblocker.match_url(url, resource_type="document", page_url=page_url)
            self._record_adblock(url, match.source, blocked=match.blocked)
            if match.blocked:
                raise BrowserDomainBlocked(
                    f"request to {host!r} was blocked by the ad/tracker filter",
                    code=None,
                )

    async def _fetch(self, url: str, allowed: list[str], *, page_url: str = "") -> tuple[str, int, str, str, bool]:
        """GET one document following redirects with per-hop policy checks.

        Returns ``(final_url, status, content_type, text, truncated)``.
        """
        client = await self._http()
        current = url
        max_bytes = min(int(getattr(self.s, "max_response_bytes", _MAX_BODY_BYTES) or _MAX_BODY_BYTES), _MAX_BODY_BYTES)
        for _hop in range(_MAX_REDIRECTS + 1):
            self._check_hop(current, allowed, page_url=page_url)
            try:
                async with client.stream("GET", current, headers=self._request_headers()) as response:
                    status = int(response.status_code)
                    content_type = str(response.headers.get("content-type", "") or "")
                    base_type = content_type.split(";", 1)[0].strip().lower()
                    if base_type and not any(base_type == t or base_type.startswith(t + "+") for t in _TEXTUAL_TYPES):
                        return current, status, base_type, "", False
                    location = response.headers.get("location")
                    if status in {301, 302, 303, 307, 308} and location:
                        current = urljoin(current, location)
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        remaining = max_bytes - size
                        if remaining <= 0:
                            truncated = True
                            break
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            size += remaining
                            truncated = True
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                    body = b"".join(chunks)
                    encoding = response.charset_encoding
                    return current, status, base_type, _decode_body(body, encoding), truncated
            except httpx.TimeoutException as exc:
                raise FetchError(
                    f"native fetch timed out after {self.s.browser_timeout_s}s",
                    code=ErrCode.TIMEOUT,
                    retryable=True,
                ) from exc
            except httpx.HTTPError as exc:
                raise FetchError(f"native fetch failed: {type(exc).__name__}", retryable=True) from exc
        raise FetchError("native fetch exceeded the redirect limit", code=ErrCode.HTTP)

    async def _load(self, page: NativePage, url: str) -> None:
        final_url, status, content_type, text, truncated = await self._fetch(
            url,
            list(page.allowed_domains),
            page_url=page.url if page.url != "about:blank" else "",
        )
        page.url = final_url
        page.status = status
        page.content_type = content_type
        page.html = text
        page.truncated = truncated
        page.warnings = []
        if not text and content_type and content_type not in _TEXTUAL_TYPES:
            page.warnings.append(f"unsupported_content_type:{content_type}")
        if truncated:
            page.warnings.append("body_truncated_at_byte_cap")
        page.generation += 1
        page.document_id = f"doc-{page.generation}"
        page.title = ""
        with contextlib.suppress(Exception):
            from ..agent_browser.snapshot import document_title

            # Only the title is needed here; the full snapshot is built lazily
            # by ``observe`` when a caller actually asks for text/elements.
            page.title = document_title(page.html)

    # -- BrowserAdapter --------------------------------------------------------

    async def new_page(self, *, allowed_domains: list[str] | None = None) -> NativePage:
        return NativePage(allowed_domains=list(allowed_domains or []))

    async def close_page(self, page: NativePage) -> None:
        page.html = ""
        page.url = "about:blank"

    async def navigate(self, page: NativePage, url: str) -> None:
        self.policy.check_url(url)
        if not host_allowed(urlsplit(url).hostname or "", page.allowed_domains):
            raise BrowserDomainBlocked(
                f"navigation to {urlsplit(url).hostname!r} is outside this session's allowlist",
                code=None,
            )
        previous = page.url
        await self._load(page, url)
        if previous and previous != "about:blank":
            page.history.append(previous)
            page.forward.clear()

    async def observe(self, page: NativePage, *, max_chars: int = 8000) -> PageObservation:
        from ..agent_browser.snapshot import build_snapshot

        html = page.html or ""
        dom_hash = _digest(html)
        cache_key = (page.generation, page.url, dom_hash, max_chars, tuple(page.warnings))
        cached = self._observe_cache.get(cache_key)
        if cached is not None:
            self._observe_cache.move_to_end(cache_key)
            return copy.deepcopy(cached)
        snap = build_snapshot(html, page.url, max_tokens=max(200, max_chars // 4), rendered=False)
        text = (snap.text or "")[:max_chars]
        challenge = detect_challenge(text, page.url, snap.title) or _detect_challenge_in_html(html)
        vendor = (
            classify_challenge_vendor(f"{text}\n{html[:_HTML_CHALLENGE_SCAN_LIMIT]}", page.url, snap.title)
            if challenge
            else ""
        )
        warnings = list(snap.warnings) + list(page.warnings)
        if not challenge and not snap.elements and len(text.strip()) < 40 and "<script" in html.lower():
            warnings.append("static_shell: little text without JavaScript; a rendering backend may be needed")
        observation = PageObservation(
            url=page.url,
            title=snap.title,
            text=text,
            elements=[e.model_dump() for e in snap.elements],
            document_id=page.document_id,
            generation=page.generation,
            dom_hash=dom_hash,
            challenge=challenge,
            challenge_vendor=vendor,
            warnings=warnings,
            rendered=False,
        )
        self._observe_cache[cache_key] = observation
        if len(self._observe_cache) > 8:
            self._observe_cache.popitem(last=False)
        return copy.deepcopy(observation)

    async def observe_document(self, page: NativePage, *, max_chars: int = 8000) -> PageObservation:
        """Document-only observation used by the read-only scrape views.

        Skips the readability text and element scan they never read. A page
        carrying any challenge marker falls back to the exact full ``observe``.
        """
        from ..agent_browser.snapshot import document_title

        html = page.html or ""
        title = document_title(html)
        if _may_be_challenge(html, page.url, title):
            return await self.observe(page, max_chars=max_chars)
        return PageObservation(
            url=page.url,
            title=title,
            text="",
            elements=[],
            document_id=page.document_id,
            generation=page.generation,
            dom_hash=_digest(html),
            challenge=False,
            challenge_vendor="",
            warnings=list(page.warnings),
            rendered=False,
        )

    async def extract(self, page: NativePage, schema: dict[str, Any], *, base_url: str = "") -> dict[str, Any]:
        return extract_from_html(page.html or "", schema, base_url=base_url or page.url)

    async def act(self, page: NativePage, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        if kind is ActionKind.NAVIGATE:
            await self.navigate(page, value or node)
            return
        if kind in {ActionKind.READ, ActionKind.EXTRACT, ActionKind.SCREENSHOT, ActionKind.SCROLL, ActionKind.HOVER}:
            return
        if kind is ActionKind.WAIT:
            await asyncio.sleep(min(max(0.0, float(int(value or 1000)) / 1000.0), 10.0))
            return
        if kind is ActionKind.BACK:
            if not page.history:
                return
            target = page.history.pop()
            page.forward.append(page.url)
            await self._load(page, target)
            return
        if kind is ActionKind.FORWARD:
            if not page.forward:
                return
            target = page.forward.pop()
            page.history.append(page.url)
            await self._load(page, target)
            return
        if kind is ActionKind.RELOAD:
            await self._load(page, page.url)
            return
        if kind is ActionKind.CLICK:
            target_url = await self._link_target(page, node)
            if target_url:
                await self.navigate(page, target_url)
                return
        raise BrowserActionRejected(
            f"the {self.name} engine cannot perform {kind.value!r}: it has no JavaScript/DOM runtime; "
            "use browser_backend=chromium or cdp for interactive actions",
            code=None,
        )

    async def _link_target(self, page: NativePage, node: str) -> str:
        """Resolve a snapshot ref/selector to a link href for click-following."""
        ref = (node or "").strip()
        if not ref:
            return ""
        observation = await self.observe(page, max_chars=2000)
        for item in observation.elements:
            if ref in {str(item.get("ref") or ""), str(item.get("selector") or "")}:
                href = str(item.get("href") or "")
                if href and urlsplit(href).scheme in {"http", "https"}:
                    return href
                return ""
        return ""

    async def reveal(self, page: NativePage) -> bool:
        return False

    def content(self, page: NativePage) -> str:
        return page.html or ""

    async def cookies(self, page: NativePage) -> list[dict[str, Any]]:
        return []

    async def close(self) -> None:
        async with self._lock:
            if self._client is not None:
                with contextlib.suppress(Exception):
                    await self._client.aclose()
                self._client = None
