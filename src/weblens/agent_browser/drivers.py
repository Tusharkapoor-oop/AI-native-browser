"""Driver abstraction for the agentic browser.

Two backends implement the same protocol:

* :class:`PlaywrightDriver` drives a real headless Chromium, so JavaScript,
  client-side routing and form submission all behave like a human session.
* :class:`HttpDriver` is a dependency-free fallback that fetches a document with
  the existing hardened HTTP client and serves a static snapshot. It cannot
  click, but it keeps ``read``/``extract``/``navigate`` working on machines with
  no browser, which matters for a CLI that must never hard-fail.

The session logic only depends on this protocol, so policy, budgeting and
evidence handling are tested against the fallback without launching a browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ..config import Settings
from ..errors import FetchError
from .models import ActionResult, ElementRef, NetworkEntry, PageSnapshot
from .policy import ActionPolicy


class DriverUnavailable(RuntimeError):
    """Raised when a backend cannot service an action at all."""


class BrowserDriver(Protocol):
    name: str
    rendered: bool

    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def goto(self, url: str, *, wait_ms: int = 0) -> tuple[PageSnapshot, str]: ...

    async def snapshot(self, *, max_tokens: int) -> PageSnapshot: ...

    async def act(self, action: str, **kwargs: Any) -> ActionResult: ...

    def tabs(self) -> list[str]: ...

    @property
    def requests(self) -> list[NetworkEntry]: ...


class HttpDriver:
    """Static-document backend: no JavaScript, no interaction."""

    name = "http"
    rendered = False

    def __init__(self, settings: Settings, fetcher: Any, policy: ActionPolicy):
        self.s = settings
        self.fetcher = fetcher
        self.policy = policy
        self._url = ""
        self._html = ""
        self._status: int | None = None
        self._last_tokens = 1200
        self._requests: list[NetworkEntry] = []

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def goto(self, url: str, *, wait_ms: int = 0) -> tuple[PageSnapshot, str]:
        self.policy.guard_url(url)
        started = time.perf_counter()
        try:
            resp = await self.fetcher.fetch(url)
        except FetchError as exc:
            self._requests.append(NetworkEntry(url=url, ok=False, error=str(exc)[:200]))
            raise DriverUnavailable(f"fetch failed: {exc}") from exc
        elapsed = (time.perf_counter() - started) * 1000
        self._url = resp.final_url or url
        self._html = resp.text or ""
        self._status = resp.status
        self._requests.append(
            NetworkEntry(
                url=self._url,
                method="GET",
                status=self._status,
                resource_type="document",
                ok=resp.ok,
                ms=round(elapsed, 2),
            )
        )
        return await self.snapshot(max_tokens=self._last_tokens), self._url

    async def snapshot(self, *, max_tokens: int) -> PageSnapshot:
        from .snapshot import build_snapshot

        self._last_tokens = max_tokens
        if not self._html:
            return PageSnapshot(url=self._url, kind="blank")
        return build_snapshot(
            self._html,
            self._url,
            status=self._status,
            max_tokens=max_tokens,
            rendered=False,
        )

    async def act(self, action: str, **kwargs: Any) -> ActionResult:
        base = action.split(":", 1)[0]
        if base in {"read", "extract"}:
            snap = await self.snapshot(max_tokens=int(kwargs.get("max_tokens") or self._last_tokens))
            return ActionResult(action="read", url=self._url, title=snap.title, snapshot=snap)
        if base == "navigate":
            url = str(kwargs.get("url") or "")
            snap, final = await self.goto(url)
            return ActionResult(action="navigate", url=final, title=snap.title, snapshot=snap)
        raise DriverUnavailable("the static HTTP backend cannot interact with a page")

    def tabs(self) -> list[str]:
        """The static backend holds exactly one document and no tab stack."""
        return [self._url] if self._url else []

    @property
    def requests(self) -> list[NetworkEntry]:
        """No network log: the fetcher owns the single request it makes."""
        return []


class PlaywrightDriver:
    """Real headless Chromium backend."""

    name = "playwright"
    rendered = True

    def __init__(self, settings: Settings, policy: ActionPolicy):
        self.s = settings
        self.policy = policy
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._pages: list[Any] = []
        self._active = 0
        self._lock = asyncio.Lock()
        self._console: list[str] = []
        self._requests: list[NetworkEntry] = []
        self._last_tokens = 1200
        self._nav_started: dict[str, float] = {}

    async def start(self) -> None:
        async with self._lock:
            if self._browser is not None:
                return
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:  # pragma: no cover - env dependent
                raise DriverUnavailable("playwright is not installed") from exc
            self._pw = await async_playwright().start()
            try:
                self._browser = await self._pw.chromium.launch(
                    headless=True,
                    args=[
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-background-networking",
                        "--disable-extensions",
                        "--disable-sync",
                        "--disable-quic",
                        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    ],
                )
            except Exception as exc:
                with contextlib.suppress(Exception):
                    await self._pw.stop()
                self._pw = None
                raise DriverUnavailable(f"chromium launch failed: {exc}") from exc
            self._context = await self._browser.new_context(
                java_script_enabled=True,
                accept_downloads=False,
                ignore_https_errors=False,
                locale="en-US",
                viewport={"width": 1366, "height": 900},
            )
            self._context.on("console", self._on_console)
            self._context.on("request", self._on_request)
            self._context.on("response", self._on_response)
            self._context.on("requestfailed", self._on_request_failed)
            await self._new_page()

    async def _new_page(self) -> Any:
        assert self._context is not None
        page = await self._context.new_page()
        page.set_default_timeout(self.s.browser_timeout_s * 1000)

        async def route_handler(route: Any) -> None:
            try:
                from urllib.parse import urlsplit

                parts = urlsplit(route.request.url)
                if parts.scheme not in {"http", "https"}:
                    await route.abort()
                    return
                if route.request.resource_type in {"image", "media", "font"}:
                    # Text and scripts are needed; heavy media is not.
                    await route.abort()
                    return
                await route.continue_()
            except Exception:
                with contextlib.suppress(Exception):
                    await route.abort()

        await page.route("**/*", route_handler)
        self._pages.append(page)
        self._active = len(self._pages) - 1
        return page

    def _on_console(self, msg: Any) -> None:
        try:
            if getattr(msg, "type", "") == "error":
                text = str(getattr(msg, "text", ""))[:300]
                if text:
                    self._console.append(text)
                    del self._console[:-20]
        except Exception:
            pass

    def _on_request(self, req: Any) -> None:
        self._nav_started[getattr(req, "url", "")] = time.perf_counter()

    def _on_response(self, resp: Any) -> None:
        try:
            url = str(getattr(resp, "url", ""))
            status = int(getattr(resp, "status", 0) or 0)
            started = self._nav_started.pop(url, None)
            ms = round((time.perf_counter() - started) * 1000, 2) if started else None
            self._requests.append(
                NetworkEntry(
                    url=url,
                    method=str(getattr(resp.request, "method", "GET")),
                    status=status,
                    resource_type=str(getattr(resp.request, "resource_type", "")),
                    ok=status < 400,
                    ms=ms,
                )
            )
            del self._requests[:-100]
        except Exception:
            pass

    def _on_request_failed(self, req: Any) -> None:
        try:
            url = str(getattr(req, "url", ""))
            self._requests.append(NetworkEntry(url=url, ok=False, error=str(getattr(req, "failure", "failed"))[:200]))
            del self._requests[:-100]
        except Exception:
            pass

    @property
    def page(self) -> Any:
        return self._pages[self._active]

    def tabs(self) -> list[str]:
        return [p.url for p in self._pages]

    @property
    def requests(self) -> list[NetworkEntry]:
        return list(self._requests)

    async def _settle(self, wait_ms: int) -> None:
        page = self.page
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=self.s.browser_timeout_s * 1000)
        if wait_ms > 0:
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(min(wait_ms, 10000))
        else:
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(350)

    async def goto(self, url: str, *, wait_ms: int = 0) -> tuple[PageSnapshot, str]:
        self.policy.guard_url(url)
        page = self.page
        try:
            response = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.s.browser_timeout_s * 1000,
            )
        except Exception as exc:
            raise DriverUnavailable(f"navigation failed: {exc}") from exc
        await self._settle(wait_ms)
        final = page.url
        self.policy.guard_url(final)
        status = int(getattr(response, "status", 0) or 0) or None
        snap = await self.snapshot(max_tokens=self._last_tokens)
        snap.status = status
        return snap, final

    async def snapshot(self, *, max_tokens: int) -> PageSnapshot:
        from .snapshot import build_snapshot

        self._last_tokens = max_tokens
        page = self.page
        html = ""
        with contextlib.suppress(Exception):
            html = await page.content()
        status = None
        with contextlib.suppress(Exception):
            resp = getattr(page, "_weblens_response", None)
            if resp is not None:
                status = int(getattr(resp, "status", 0) or 0) or None
        if not html:
            return PageSnapshot(url=page.url, kind="blank", rendered=True)
        return build_snapshot(html, page.url, status=status, max_tokens=max_tokens, rendered=True)

    async def _resolve(self, target: str) -> Any:
        """Resolve an ``e12`` ref or a CSS selector to a locator."""
        page = self.page
        ref: ElementRef | None = None
        if target.startswith("e") and target[1:].isdigit():
            snap = await self.snapshot(max_tokens=self._last_tokens)
            ref = snap.element(target)
            if ref is None:
                raise DriverUnavailable(f"unknown element ref: {target}")
            selector = ref.selector
        else:
            selector = target
        locator = page.locator(selector).first
        return locator

    async def act(self, action: str, **kwargs: Any) -> ActionResult:
        base = action.split(":", 1)[0]
        page = self.page
        if base == "navigate":
            snap, final = await self.goto(str(kwargs.get("url") or ""), wait_ms=int(kwargs.get("wait_ms") or 0))
            return ActionResult(action="navigate", url=final, title=snap.title, status=snap.status, snapshot=snap)
        if base in {"read", "extract"}:
            snap = await self.snapshot(max_tokens=int(kwargs.get("max_tokens") or self._last_tokens))
            return ActionResult(action="read", url=page.url, title=snap.title, snapshot=snap)
        if base == "click":
            target = str(kwargs.get("ref") or kwargs.get("selector") or "")
            locator = await self._resolve(target)
            await locator.click(timeout=self.s.browser_timeout_s * 1000)
            await self._settle(int(kwargs.get("wait_ms") or 0))
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="click", url=page.url, title=snap.title, snapshot=snap)
        if base == "type":
            target = str(kwargs.get("ref") or kwargs.get("selector") or "")
            text = str(kwargs.get("text") or "")
            locator = await self._resolve(target)
            if kwargs.get("clear", True):
                with contextlib.suppress(Exception):
                    await locator.fill("")
            await locator.type(text, timeout=self.s.browser_timeout_s * 1000)
            if kwargs.get("submit"):
                await locator.press("Enter")
                await self._settle(int(kwargs.get("wait_ms") or 0))
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="type", url=page.url, title=snap.title, snapshot=snap)
        if base == "press":
            target = str(kwargs.get("ref") or kwargs.get("selector") or "")
            key = str(kwargs.get("key") or "Enter")
            if target:
                locator = await self._resolve(target)
                await locator.press(key)
            else:
                await page.keyboard.press(key)
            await self._settle(int(kwargs.get("wait_ms") or 0))
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="press", url=page.url, title=snap.title, snapshot=snap)
        if base == "select":
            target = str(kwargs.get("ref") or kwargs.get("selector") or "")
            value = str(kwargs.get("value") or kwargs.get("label") or "")
            locator = await self._resolve(target)
            with contextlib.suppress(Exception):
                await locator.select_option(label=value)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="select", url=page.url, title=snap.title, snapshot=snap)
        if base == "scroll":
            amount = int(kwargs.get("amount") or 800)
            with contextlib.suppress(Exception):
                await page.mouse.wheel(0, amount)
            await self._settle(250)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="scroll", url=page.url, title=snap.title, snapshot=snap)
        if base == "hover":
            target = str(kwargs.get("ref") or kwargs.get("selector") or "")
            locator = await self._resolve(target)
            with contextlib.suppress(Exception):
                await locator.hover()
            await self._settle(200)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="hover", url=page.url, title=snap.title, snapshot=snap)
        if base == "wait":
            await self._settle(int(kwargs.get("wait_ms") or 1000))
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="wait", url=page.url, title=snap.title, snapshot=snap)
        if base == "back":
            with contextlib.suppress(Exception):
                await page.go_back()
            await self._settle(0)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="back", url=page.url, title=snap.title, snapshot=snap)
        if base == "forward":
            with contextlib.suppress(Exception):
                await page.go_forward()
            await self._settle(0)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="forward", url=page.url, title=snap.title, snapshot=snap)
        if base == "reload":
            with contextlib.suppress(Exception):
                await page.reload()
            await self._settle(0)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="reload", url=page.url, title=snap.title, snapshot=snap)
        if base == "submit":
            target = str(kwargs.get("ref") or kwargs.get("selector") or "")
            if target:
                locator = await self._resolve(target)
                await locator.press("Enter")
            else:
                with contextlib.suppress(Exception):
                    await page.keyboard.press("Enter")
            await self._settle(int(kwargs.get("wait_ms") or 0))
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="submit", url=page.url, title=snap.title, snapshot=snap)
        if base == "tabs":
            tabs = self.tabs()
            return ActionResult(action="tabs", url=page.url, detail=f"{len(tabs)} tabs", warnings=tabs[:20])
        if base == "close_tab":
            if len(self._pages) > 1:
                with contextlib.suppress(Exception):
                    await page.close()
                self._pages.pop(self._active)
                self._active = max(0, len(self._pages) - 1)
            snap = await self.snapshot(max_tokens=self._last_tokens)
            return ActionResult(action="close_tab", url=self.page.url, title=snap.title, snapshot=snap)
        raise DriverUnavailable(f"unsupported action: {action}")

    async def close(self) -> None:
        for page in list(self._pages):
            with contextlib.suppress(Exception):
                await page.close()
        self._pages.clear()
        if self._context is not None:
            with contextlib.suppress(Exception):
                await self._context.close()
            self._context = None
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None


async def open_driver(
    settings: Settings,
    fetcher: Any,
    policy: ActionPolicy,
    *,
    prefer_browser: bool = True,
) -> BrowserDriver:
    """Pick the best available backend, degrading honestly."""
    if prefer_browser:
        playwright_driver = PlaywrightDriver(settings, policy)
        try:
            await playwright_driver.start()
            return playwright_driver
        except DriverUnavailable:
            with contextlib.suppress(Exception):
                await playwright_driver.close()
    http_driver = HttpDriver(settings, fetcher, policy)
    await http_driver.start()
    return http_driver


Timeouted = Callable[..., Awaitable[Any]]
