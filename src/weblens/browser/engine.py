"""Browser engines behind one adapter protocol.

``BrowserEngine`` drives a real headless Chromium through a pinned loopback
egress proxy. ``FakeBrowserEngine`` implements the same protocol with an
in-memory page so the session runtime, approval lifecycle and budget accounting
can be tested without launching a browser.

The runtime never touches Playwright directly: it only sees
:class:`BrowserAdapter`. That is what makes the policy layer testable and what
keeps a missing Chromium from turning into an untested code path.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from ..config import Settings
from ..errors import BrowserDomainBlocked, BrowserStaleElement
from ..net.browser_proxy import BrowserEgressProxy
from ..net.headers import HeaderRotator
from ..net.ssrf import DestinationPolicy
from .adblock import AdBlocker, cosmetic_init_script

# --- action vocabulary ---------------------------------------------------------


class ActionKind(StrEnum):
    """Every action the runtime may dispatch. Anything else is rejected."""

    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    PRESS = "press"
    SUBMIT = "submit"
    SELECT = "select"
    SCROLL = "scroll"
    HOVER = "hover"
    WAIT = "wait"
    BACK = "back"
    FORWARD = "forward"
    RELOAD = "reload"
    READ = "read"
    EXTRACT = "extract"
    SCREENSHOT = "screenshot"
    CLOSE = "close"


# Actions that cannot change remote state and therefore never need approval.
READ_ONLY_ACTIONS = frozenset(
    {
        ActionKind.NAVIGATE,
        ActionKind.SCROLL,
        ActionKind.HOVER,
        ActionKind.WAIT,
        ActionKind.BACK,
        ActionKind.FORWARD,
        ActionKind.RELOAD,
        ActionKind.READ,
        ActionKind.EXTRACT,
        ActionKind.SCREENSHOT,
    }
)

# Actions that always require an explicit approval, whatever the element is
# called. A keyword list can only catch the labels someone thought of; a
# button labelled "Continue" can still submit an order form, and a page is
# free to rename it tomorrow. The reviewed contract is therefore the stricter
# one: every click and every submit is approval-gated, and the label list is
# kept only to *classify* an action that is already gated.
ALWAYS_APPROVAL_ACTIONS = frozenset(
    {
        ActionKind.CLICK,
        ActionKind.SUBMIT,
    }
)

# Words in an accessible name or href that mark a click as consequential.
MUTATING_WORDS = frozenset(
    {
        "buy",
        "purchase",
        "checkout",
        "pay",
        "order",
        "subscribe",
        "donate",
        "transfer",
        "send",
        "submit",
        "delete",
        "remove",
        "cancel",
        "unsubscribe",
        "confirm",
        "publish",
        "post",
        "tweet",
        "comment",
        "invite",
        "accept",
        "approve",
        "sign up",
        "register",
        "book",
        "reserve",
        "apply",
        "upload",
        "grant",
        "revoke",
        "reset",
        "deactivate",
    }
)

_CHALLENGE_MARKERS = (
    "captcha",
    "are you a robot",
    "verify you are human",
    "checking your browser",
    "cf-challenge",
    "enable javascript and cookies",
    "unusual traffic",
)


@dataclass(frozen=True, slots=True)
class VerificationPredicate:
    """A deterministic post-condition. Unobserved success is never success."""

    text_contains: str | None = None
    url_contains: str | None = None
    selector_present: str | None = None

    def is_empty(self) -> bool:
        return not (self.text_contains or self.url_contains or self.selector_present)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text_contains": self.text_contains,
            "url_contains": self.url_contains,
            "selector_present": self.selector_present,
        }


@dataclass(slots=True)
class PageObservation:
    """Bounded, JSON-ready view of a live document.

    Kept mutable on purpose: the runtime, tests and the dashboard all read the
    current page state off one object instead of re-querying the driver.
    """

    url: str = "about:blank"
    title: str = ""
    text: str = ""
    elements: list[dict[str, Any]] = field(default_factory=list)
    document_id: str = ""
    generation: int = 0
    dom_hash: str = ""
    challenge: bool = False
    warnings: list[str] = field(default_factory=list)
    rendered: bool = True
    # Prompt-injection signals found in the *page's own content*. This is the
    # data/instruction boundary: the text below is untrusted data, and these
    # names say how it tried to stop being data. Empty means nothing matched -
    # it is not a safety guarantee, only the absence of a known signal.
    injection: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "text": self.text,
            "elements": list(self.elements),
            "document_id": self.document_id,
            "generation": self.generation,
            "dom_hash": self.dom_hash,
            "challenge": self.challenge,
            "warnings": list(self.warnings),
            "rendered": self.rendered,
            "injection": list(self.injection),
        }

    def element(self, ref: str) -> dict[str, Any] | None:
        for item in self.elements:
            if item.get("ref") == ref or item.get("selector") == ref:
                return item
        return None


def detect_challenge(text: str, url: str = "") -> bool:
    """Heuristic bot-wall detection. A challenge is ``blocked``, never success."""
    haystack = f"{url}\n{text}".lower()
    return any(marker in haystack for marker in _CHALLENGE_MARKERS)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def _entry_host(entry: str) -> str:
    """Reduce one allowlist entry to a bare hostname.

    Callers reasonably write either ``example.com`` or the URL they are about to
    visit (``https://example.com:8443/path``). Comparing the raw string against a
    hostname made the second form match nothing, which surfaced as a bogus
    "redirected outside the allowlist" error on a navigation that never
    redirected. Parse whatever was given down to its host.
    """
    raw = str(entry).strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        candidate = raw
    elif raw.startswith("//"):
        candidate = raw  # protocol-relative, already has an authority
    else:
        candidate = "//" + raw
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        host = raw
    return host.lstrip(".").rstrip(".")


def host_allowed(host: str, allowed: list[str] | tuple[str, ...]) -> bool:
    """True when ``host`` is inside the allowlist.

    Matching is suffix-safe: ``docs.example.com`` matches ``example.com`` and
    ``notexample.com`` does not. Entries may be bare hosts or full URLs; both
    reduce to the same hostname. An empty allowlist means *no restriction*,
    which is the documented meaning of "any public host"; egress is still
    governed by ``DestinationPolicy`` in that case.
    """
    host = (host or "").lower().strip().rstrip(".")
    if not allowed:
        return True
    for entry in allowed:
        entry_host = _entry_host(entry)
        if not entry_host:
            continue
        if host == entry_host or host.endswith("." + entry_host):
            return True
    return False


def _url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def resolve_node(node: str, elements: list[dict[str, Any]] | None) -> str:
    """Turn a snapshot ref (``e3``) into the CSS selector that reaches it.

    A ref is only meaningful against the observation it came from. Without this
    mapping the real engine hands ``e3`` straight to Playwright as a CSS type
    selector, which matches nothing and silently times out - the exact failure
    mode that makes an agent retry a click forever.
    """
    ref = (node or "").strip()
    if not ref or re.fullmatch(r"e\d+", ref) is None:
        return node
    for item in elements or []:
        if str(item.get("ref") or "") == ref:
            return str(item.get("selector") or "") or node
    return node


def fatal_redirect(original: str, final: str, allowed: list[str]) -> str | None:
    """Return the offending host when a navigation left the allowlist.

    ``navigate`` checks the URL it was given. A 302 to another host is a
    different request, so the post-navigation URL has to be checked too or the
    allowlist is advisory.
    """
    if not allowed:
        return None
    start = _url_host(original)
    end = _url_host(final)
    if not end or host_allowed(end, allowed):
        return None
    return end or start


# A stable, minimal browser fingerprint. Not a detector-defeating stack: it
# removes the one flag every site reads first (``navigator.webdriver``) and
# makes the runtime look like a normal Chrome to the cheap checks that would
# otherwise serve a challenge page instead of content.
_STEALTH_INIT = """
(() => {
  try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  } catch (e) {}
  try {
    if (!window.chrome) {
      Object.defineProperty(window, 'chrome', {
        value: { runtime: {}, app: { isInstalled: false } },
      });
    }
  } catch (e) {}
  try {
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
  } catch (e) {}
  try {
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
  } catch (e) {}
})();
"""


class BrowserAdapter(Protocol):
    """What the runtime needs from a browser. Nothing else."""

    name: str

    async def new_page(self, *, allowed_domains: list[str]) -> Any: ...

    async def close_page(self, page: Any) -> None: ...

    async def navigate(self, page: Any, url: str) -> None: ...

    async def observe(self, page: Any, *, max_chars: int) -> PageObservation: ...

    async def act(self, page: Any, kind: ActionKind, *, node: str = "", value: str = "") -> None: ...

    async def close(self) -> None: ...

    async def reveal(self, page: Any) -> bool: ...


# ``reveal`` surfaces the session's window for an explicit manual takeover and
# returns True only when a window was actually shown. Headless engines return
# False; the runtime treats a missing ``reveal`` the same way, so a minimal
# adapter keeps working and the takeover still pauses the agent.


# --- fake engine ----------------------------------------------------------------


@dataclass(slots=True)
class FakePage:
    """A page that never leaves memory. Drives every deterministic test."""

    url: str = "about:blank"
    title: str = ""
    text: str = ""
    challenge: bool = False
    document_id: str = ""
    generation: int = 0
    elements: list[dict[str, Any]] = field(default_factory=list)
    dom_hash: str = ""
    allowed_domains: list[str] = field(default_factory=list)


class FakeBrowserEngine:
    """Deterministic adapter used by tests and by ``--dry-run`` diagnostics."""

    name = "fake"

    def __init__(self, settings: Settings | None = None):
        self.s = settings
        self.pages: list[FakePage] = []
        self.dispatched: list[tuple[str, str, str]] = []
        self.revealed: list[FakePage] = []
        self._seq = 0

    async def reveal(self, page: FakePage) -> bool:
        self.revealed.append(page)
        return True

    async def new_page(self, *, allowed_domains: list[str] | None = None) -> FakePage:
        self._seq += 1
        page = FakePage(
            document_id=f"doc-{self._seq}",
            allowed_domains=list(allowed_domains or []),
        )
        page.dom_hash = _digest(page.document_id)
        self.pages.append(page)
        return page

    async def close_page(self, page: FakePage) -> None:
        if page in self.pages:
            self.pages.remove(page)

    async def navigate(self, page: FakePage, url: str) -> None:
        page.url = url
        page.generation += 1
        page.document_id = f"doc-{self._seq}-{page.generation}"
        page.dom_hash = _digest(page.document_id, url)
        page.challenge = detect_challenge(page.text, url)

    async def observe(self, page: FakePage, *, max_chars: int = 8000) -> PageObservation:
        page.challenge = page.challenge or detect_challenge(page.text, page.url)
        return PageObservation(
            url=page.url,
            title=page.title,
            text=page.text[:max_chars],
            elements=list(page.elements),
            document_id=page.document_id,
            generation=page.generation,
            dom_hash=page.dom_hash,
            challenge=page.challenge,
        )

    async def act(self, page: FakePage, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        self.dispatched.append((kind.value, node, value))
        if kind is ActionKind.CLICK or kind is ActionKind.SUBMIT:
            page.generation += 1
            page.document_id = f"{page.document_id}-{page.generation}"
            page.dom_hash = _digest(page.document_id)

    async def close(self) -> None:
        self.pages.clear()


# --- real engine ----------------------------------------------------------------


class BrowserEngine:
    """A browser process factory; every session receives an isolated context."""

    name = "chromium"

    def __init__(self, settings: Settings):
        self.s = settings
        self.policy = DestinationPolicy(settings)
        self.headers = HeaderRotator(accept_language=settings.accept_language)
        self._visible = bool(getattr(settings, "browser_visible", False))
        self.adblock_enabled = bool(getattr(settings, "browser_adblock_enabled", True))
        self.adblock_cosmetic = bool(getattr(settings, "browser_adblock_cosmetic", True))
        self.adblocker = AdBlocker.from_settings(settings) if self.adblock_enabled else None
        self._pw: Any = None
        self._browser: Any = None
        self._proxy: BrowserEgressProxy | None = None
        self._lock = asyncio.Lock()

    def _configure_temp(self) -> None:
        """Point Playwright's driver at a writable temp directory.

        The driver (Node) creates ``playwright-artifacts-*`` / profile dirs with
        ``mkdtemp`` under the process temp, and the launch fails with ``EPERM``
        before Chromium starts when that directory is not writable. The driver
        inherits ``os.environ`` from this process, so setting ``TEMP``/``TMP``
        here fixes the cause while keeping the isolated ``launch()`` path and its
        per-session contexts. This is a process-wide mutation; it only happens
        when ``browser_temp_dir`` is explicitly configured.
        """
        if not self.s.browser_temp_dir:
            return
        base = Path(self.s.browser_temp_dir)
        base.mkdir(parents=True, exist_ok=True)
        os.environ.update({"TEMP": str(base), "TMP": str(base), "TMPDIR": str(base)})

    async def _ensure(self) -> Any:
        if self._browser is not None:
            return self._browser
        async with self._lock:
            if self._browser is not None:
                return self._browser
            from playwright.async_api import async_playwright  # type: ignore[import-not-found,unused-ignore]

            proxy = BrowserEgressProxy(self.s, self.policy)
            proxy_url = await proxy.start()
            self._proxy = proxy
            args = [
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-extensions",
                "--disable-sync",
                "--disable-quic",
                "--dns-prefetch-disable",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--proxy-bypass-list=<-loopback>",
            ]
            self._configure_temp()
            try:
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    # Background by default: no window, no desktop focus. Only
                    # an explicit WEBLENS_BROWSER_VISIBLE=true launches headed,
                    # and even then it is a separate process and profile from
                    # whatever browser the user is running.
                    headless=not self._visible,
                    proxy={"server": proxy_url},
                    args=args,
                )
            except Exception:
                await self._stop_process()
                raise
            return self._browser

    async def reveal(self, page: Any) -> bool:
        """Surface the session window for a manual takeover, if one exists.

        A headless browser has no window to show: saying otherwise would tell
        the operator to look at a desktop that has nothing on it. Only a browser
        launched with ``browser_visible`` is brought to the front, and only on
        an explicit handoff request - never on ordinary work.
        """
        if self._browser is None or not self._visible:
            return False
        try:
            await page.bring_to_front()
            return True
        except Exception:
            return False

    async def new_page(self, *, allowed_domains: list[str] | None = None) -> Any:
        await self._ensure()
        assert self._browser is not None
        context = await self._browser.new_context(
            java_script_enabled=True,
            service_workers="block",
            accept_downloads=False,
            ignore_https_errors=False,
            viewport={"width": 1366, "height": 900},
            **self.headers.browser_context_kwargs("default", locale="en-US"),
        )
        try:
            page = await context.new_page()
            page.set_default_timeout(self.s.browser_timeout_s * 1000)
            with contextlib.suppress(Exception):
                await context.add_init_script(_STEALTH_INIT)
            if self.adblock_enabled and self.adblock_cosmetic:
                with contextlib.suppress(Exception):
                    await context.add_init_script(cosmetic_init_script())
            page._weblens_state = {
                "generation": 0,
                "document_id": "doc-1",
                "allowed": list(allowed_domains or []),
                "url": str(getattr(page, "url", "") or ""),
            }

            async def route_handler(route: Any) -> None:
                try:
                    request = route.request
                    parts = urlsplit(request.url)
                    if parts.scheme not in {"http", "https"} or parts.username or parts.password:
                        await route.abort()
                        return
                    self.policy.check_hostname(parts.hostname or "")
                    self.policy.check_port(parts.port or (443 if parts.scheme == "https" else 80))
                    # The session allowlist is not only checked before
                    # ``navigate``: a click, form post or script redirect can
                    # issue a request the runtime never sees. Abort it here, so
                    # the allowlist is a network boundary rather than advice.
                    state = getattr(page, "_weblens_state", None)
                    allowed = list(state.get("allowed") or []) if isinstance(state, dict) else []
                    if not host_allowed(parts.hostname or "", allowed):
                        await route.abort()
                        return
                    if request.resource_type in {"image", "media", "font", "stylesheet"}:
                        await route.abort()
                        return
                    if self.adblocker is not None and self.adblocker.blocks_url(request.url):
                        await route.abort()
                        return
                    await route.continue_()
                except Exception:
                    await route.abort()

            await page.route("**/*", route_handler)
            return page
        except Exception:
            # A failure after ``new_context`` would otherwise leak the context
            # (and its process/storage state) until the entire engine stops.
            with contextlib.suppress(Exception):
                await context.close()
            raise

    async def close_page(self, page: Any) -> None:
        context = getattr(page, "context", None)
        try:
            await page.close()
        finally:
            # Each page owns a fresh browser context (profile/storage); closing
            # only the page would keep the context alive until process exit.
            if context is not None:
                with contextlib.suppress(Exception):
                    await context.close()

    async def navigate(self, page: Any, url: str) -> None:
        self.policy.check_url(url)
        await page.goto(url, wait_until="domcontentloaded", timeout=self.s.browser_timeout_s * 1000)
        with contextlib.suppress(Exception):
            await page.wait_for_timeout(350)
        state = getattr(page, "_weblens_state", None)
        if isinstance(state, dict):
            state["generation"] = int(state.get("generation", 0)) + 1
            state["document_id"] = f"doc-{state['generation']}"
            state["url"] = str(getattr(page, "url", "") or "")
            # A redirect is a second request to a host the caller never named.
            # Check where we actually landed, not just where we asked to go.
            allowed = list(state.get("allowed") or [])
            offender = fatal_redirect(url, str(getattr(page, "url", "")), allowed)
            if offender is not None:
                raise BrowserDomainBlocked(
                    f"navigation was redirected to {offender!r}, outside this session's allowlist",
                    code=None,
                )

    async def observe(self, page: Any, *, max_chars: int = 8000) -> PageObservation:
        from ..agent_browser.snapshot import build_snapshot

        html = ""
        with contextlib.suppress(Exception):
            html = await page.content()
        snap = build_snapshot(html, page.url, max_tokens=max(200, max_chars // 4), rendered=True)
        state = getattr(page, "_weblens_state", {}) or {}
        current_url = str(getattr(page, "url", "") or "")
        if isinstance(state, dict) and state.get("url") != current_url:
            # A click or submit can navigate without going through ``navigate``
            # (a form post, a link, a script redirect). The URL moving is a new
            # document: advance the generation so every action prepared against
            # the previous page is rejected as stale instead of being dispatched
            # against whatever now occupies the same node label.
            state["generation"] = int(state.get("generation", 0)) + 1
            state["document_id"] = f"doc-{state['generation']}"
            state["url"] = current_url
        text = (snap.text or "")[:max_chars]
        return PageObservation(
            url=page.url,
            title=snap.title,
            text=text,
            elements=[e.model_dump() for e in snap.elements],
            document_id=str(state.get("document_id", "doc-1")),
            generation=int(state.get("generation", 0)),
            dom_hash=_digest(html),
            challenge=detect_challenge(text, page.url),
            warnings=list(snap.warnings),
        )

    async def act(self, page: Any, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        if kind is ActionKind.NAVIGATE:
            await self.navigate(page, value or node)
            return
        if kind in {ActionKind.READ, ActionKind.EXTRACT, ActionKind.SCREENSHOT}:
            return
        if kind is ActionKind.WAIT:
            await page.wait_for_timeout(min(int(value or 1000), 10000))
            return
        if kind is ActionKind.SCROLL:
            await page.mouse.wheel(0, int(value or 800))
            return
        if kind is ActionKind.BACK:
            await page.go_back()
            self._enforce_landing(page)
            return
        if kind is ActionKind.FORWARD:
            await page.go_forward()
            self._enforce_landing(page)
            return
        if kind is ActionKind.RELOAD:
            await page.reload()
            self._enforce_landing(page)
            return
        target = await self._resolve_target(page, node)
        locator = page.locator(target).first
        if kind is ActionKind.CLICK:
            await locator.click(timeout=self.s.browser_timeout_s * 1000)
        elif kind is ActionKind.TYPE:
            await locator.fill(value)
        elif kind is ActionKind.PRESS:
            await locator.press(value or "Enter")
        elif kind is ActionKind.SUBMIT:
            await locator.press("Enter")
        elif kind is ActionKind.SELECT:
            await locator.select_option(label=value)
        elif kind is ActionKind.HOVER:
            await locator.hover()
        else:
            raise ValueError(f"unsupported action: {kind}")  # pragma: no cover - ActionKind is exhaustive
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=self.s.browser_timeout_s * 1000)
        if kind in {ActionKind.CLICK, ActionKind.SUBMIT, ActionKind.PRESS}:
            self._enforce_landing(page)

    @staticmethod
    def _enforce_landing(page: Any) -> None:
        """Refuse to keep using a page an action navigated off the allowlist."""
        state = getattr(page, "_weblens_state", None)
        if not isinstance(state, dict):
            return
        allowed = list(state.get("allowed") or [])
        current = str(getattr(page, "url", "") or "")
        offender = fatal_redirect(str(state.get("url") or current), current, allowed)
        if offender is not None:
            raise BrowserDomainBlocked(
                f"action navigated to {offender!r}, outside this session's allowlist",
                code=None,
            )

    async def _resolve_target(self, page: Any, node: str) -> str:
        """Map a snapshot ref to its CSS selector using the live document.

        The caller is told to act on ``e3``. Playwright has never heard of that
        ref, so an unresolved ref would be used as a CSS type selector, match
        nothing, and hang until timeout. Resolve it against the current snapshot
        instead. A ref that no longer exists raises rather than clicking
        whatever happens to be first on the page.
        """
        if re.fullmatch(r"e\d+", (node or "").strip()) is None:
            return node
        try:
            observation = await self.observe(page, max_chars=self.s.browser_max_text_chars)
        except Exception:
            return node
        resolved = resolve_node(node, observation.elements)
        if resolved == node:
            raise BrowserStaleElement(
                f"element ref {node!r} is not present in the current document; observe again before acting",
                code=None,
            )
        return resolved

    async def _stop_process(self) -> None:
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None
        if self._proxy is not None:
            with contextlib.suppress(Exception):
                await self._proxy.close()
            self._proxy = None

    async def close(self) -> None:
        async with self._lock:
            await self._stop_process()


def is_mutating(
    node_name: str,
    node_href: str = "",
    kind: ActionKind | None = None,
    *,
    elements: list[dict[str, Any]] | None = None,
) -> bool:
    """True when an action could spend money, delete data or send a message.

    ``node_name`` may be a CSS selector, visible text, *or* a snapshot ref such
    as ``e3``. A ref is resolved against ``elements`` first: matching only the
    literal string ``"e3"`` against ``MUTATING_WORDS`` would silently let a
    "Buy now" button through as a read-only click. That gap is the whole reason
    this function takes the element list.
    """
    if kind in {ActionKind.SUBMIT, ActionKind.SELECT}:
        return True
    probes: list[str] = [node_name, node_href]

    ref = (node_name or "").strip()
    if elements and re.fullmatch(r"e\d+", ref):
        for item in elements:
            if item.get("ref") == ref:
                probes.extend(str(item.get(key) or "") for key in ("name", "href", "placeholder", "input_type", "role"))
                # An element that is itself a submit control is consequential
                # regardless of what it is called.
                if str(item.get("input_type") or "").lower() in {"submit", "image"}:
                    return True
                if str(item.get("role") or "").lower() == "form":
                    return True
                break

    probe = " ".join(probes).lower()
    return any(word in probe for word in MUTATING_WORDS)


def epoch_now() -> float:
    return time.time()


__all__ = [
    "ALWAYS_APPROVAL_ACTIONS",
    "ActionKind",
    "BrowserAdapter",
    "BrowserEngine",
    "FakeBrowserEngine",
    "FakePage",
    "MUTATING_WORDS",
    "PageObservation",
    "READ_ONLY_ACTIONS",
    "VerificationPredicate",
    "detect_challenge",
    "is_mutating",
]

_ = re  # kept for future selector normalisation; import is intentional
