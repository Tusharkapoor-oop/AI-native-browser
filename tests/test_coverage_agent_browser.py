"""Offline coverage for the agentic-browser drivers, session and extraction.

Every backend here is either the static :class:`HttpDriver` with a fake
fetcher, or a :class:`PlaywrightDriver` wired to a deterministic fake
``playwright.async_api`` module injected through ``sys.modules``.  No real
browser is launched and no network is touched.
"""

from __future__ import annotations

import ipaddress
import socket
import sys
import types
from typing import Any

import pytest
from lxml import html as lxml_html

from weblens.agent_browser import snapshot as snapshot_module
from weblens.agent_browser.drivers import (
    DriverUnavailable,
    HttpDriver,
    PlaywrightDriver,
    open_driver,
)
from weblens.agent_browser.extraction import ExtractionEngine, ExtractionResult
from weblens.agent_browser.models import PageSnapshot
from weblens.agent_browser.policy import ActionPolicy
from weblens.agent_browser.session import BrowserSession, _rank_passages, _split_sentences
from weblens.agent_browser.snapshot import build_snapshot, snapshot_for_error
from weblens.config import Settings
from weblens.errors import BlockedURLError, FetchError, WebLensError
from weblens.net import FetchResponse

HTML = """<html><head><title>Hello Page</title></head><body>
<h1>Welcome</h1><p>Some readable content for the snapshot builder to extract.</p>
<a href="/next">Next page</a><button id="go">Go</button>
</body></html>"""


def _response(
    url: str = "https://example.com/",
    *,
    status: int = 200,
    body: str = HTML,
    ctype: str = "text/html",
    final_url: str | None = None,
) -> FetchResponse:
    return FetchResponse(
        url=url,
        final_url=url if final_url is None else final_url,
        status=status,
        headers={"content-type": ctype},
        body=body.encode("utf-8"),
        fetched_at="2025-01-01T00:00:00Z",
    )


class FakeFetcher:
    def __init__(self, response: FetchResponse | Exception | None = None) -> None:
        self.response = response
        self.calls: list[str] = []

    async def fetch(self, url: str, **kwargs: Any) -> FetchResponse:
        self.calls.append(url)
        if isinstance(self.response, Exception):
            raise self.response
        if self.response is not None:
            return self.response
        return _response(url)


def _settings(tmp_path) -> Settings:
    return Settings(cache_dir=tmp_path / "cache", cache_enabled=False, allow_browser=True)


def _policy(**kwargs: Any) -> ActionPolicy:
    # allow_private avoids DNS lookups, keeping the test purely offline.
    defaults: dict[str, Any] = {"allow_private": True, "allowed_domains": ["example.com"]}
    defaults.update(kwargs)
    return ActionPolicy(**defaults)


# --- HttpDriver -----------------------------------------------------------------


async def test_http_driver_navigate_read_extract_and_tabs(tmp_path):
    fetcher = FakeFetcher()
    policy = _policy()
    driver = HttpDriver(_settings(tmp_path), fetcher, policy)
    await driver.start()
    assert driver.name == "http"
    assert driver.rendered is False
    assert driver.tabs() == []

    snap, final = await driver.goto("https://example.com/start")
    assert final == "https://example.com/start"
    assert snap.title == "Hello Page"
    assert snap.rendered is False
    assert driver.tabs() == ["https://example.com/start"]
    assert driver.requests == []
    assert driver._requests[-1].status == 200
    assert driver._requests[-1].resource_type == "document"
    assert driver._requests[-1].ok is True

    read = await driver.act("read:body", max_tokens=300)
    assert read.action == "read"
    assert read.url == "https://example.com/start"
    assert read.title == "Hello Page"
    assert read.snapshot is not None

    extracted = await driver.act("extract")
    assert extracted.action == "read"
    assert extracted.snapshot is not None

    navigated = await driver.act("navigate", url="https://example.com/second")
    assert navigated.action == "navigate"
    assert navigated.url == "https://example.com/second"
    assert fetcher.calls[-1] == "https://example.com/second"

    with pytest.raises(DriverUnavailable, match="cannot interact"):
        await driver.act("click", ref="e1")

    await driver.close()
    await driver.start()


async def test_http_driver_final_url_and_blank_snapshot(tmp_path):
    fetcher = FakeFetcher(
        _response(
            "https://example.com/old",
            final_url="https://example.com/new",
            status=204,
            body="",
        )
    )
    driver = HttpDriver(_settings(tmp_path), fetcher, ActionPolicy(allow_private=True))
    snap, final = await driver.goto("https://example.com/old")
    assert final == "https://example.com/new"
    assert driver.tabs() == ["https://example.com/new"]
    assert snap.kind == "blank"
    assert snap.url == "https://example.com/new"

    blank = await driver.snapshot(max_tokens=50)
    assert blank.kind == "blank"


async def test_http_driver_fetch_error_is_recorded_and_raised(tmp_path):
    fetcher = FakeFetcher(FetchError("network down"))
    driver = HttpDriver(_settings(tmp_path), fetcher, _policy())
    with pytest.raises(DriverUnavailable, match="fetch failed: network down"):
        await driver.goto("https://example.com/fail")
    assert len(driver._requests) == 1
    entry = driver._requests[0]
    assert entry.ok is False
    assert entry.url == "https://example.com/fail"
    assert "network down" in (entry.error or "")
    assert driver.tabs() == []


async def test_http_driver_guard_url_blocks_before_fetch(tmp_path):
    fetcher = FakeFetcher()
    driver = HttpDriver(_settings(tmp_path), fetcher, _policy())
    with pytest.raises(BlockedURLError):
        await driver.goto("ftp://example.com/file")
    assert fetcher.calls == []


async def test_open_driver_prefers_browser_and_falls_back(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    policy = _policy()
    fetcher = FakeFetcher()

    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    driver = await open_driver(settings, fetcher, policy, prefer_browser=True)
    assert isinstance(driver, HttpDriver)

    explicit = await open_driver(settings, fetcher, policy, prefer_browser=False)
    assert isinstance(explicit, HttpDriver)


async def test_open_driver_returns_playwright_when_start_succeeds(tmp_path, monkeypatch):
    _install_fake_playwright(monkeypatch, FakePage())
    driver = await open_driver(_settings(tmp_path), FakeFetcher(), _policy(), prefer_browser=True)
    assert isinstance(driver, PlaywrightDriver)
    await driver.close()
    assert driver._pages == []


# --- PlaywrightDriver with fakes ------------------------------------------------


class FakeKeyboard:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    async def press(self, key: str) -> None:
        self.page.keyboard_presses.append(key)


class FakeMouse:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    async def wheel(self, x: int, y: int) -> None:
        self.page.wheels.append((x, y))


class FakeLocator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> FakeLocator:
        return self

    def _record(self, name: str, **kwargs: Any) -> None:
        self.page.locator_calls.append((self.selector, name, kwargs))

    async def click(self, **kwargs: Any) -> None:
        self._record("click", **kwargs)

    async def fill(self, value: str) -> None:
        self._record("fill", value=value)

    async def type(self, text: str, **kwargs: Any) -> None:
        self._record("type", text=text, **kwargs)

    async def press(self, key: str) -> None:
        self._record("press", key=key)
        if self.page.fail_locator_press:
            raise RuntimeError("press failed")

    async def select_option(self, **kwargs: Any) -> None:
        self._record("select_option", **kwargs)

    async def hover(self) -> None:
        self._record("hover")


class FakePage:
    def __init__(self, url: str = "https://example.com/") -> None:
        self.url = url
        self.html = HTML
        self.content_error = False
        self.timeouts: list[float] = []
        self.routes: list[tuple[str, Any]] = []
        self.locator_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.keyboard_presses: list[str] = []
        self.wheels: list[tuple[int, int]] = []
        self.waits: list[int] = []
        self.actions: list[str] = []
        self.closed = False
        self.goto_calls: list[dict[str, Any]] = []
        self.goto_response: FakeResponse | None = FakeResponse(status=200)
        self.goto_error: Exception | None = None
        self.goto_redirect: str | None = None
        self.fail_locator_press = False
        self.keyboard = FakeKeyboard(self)
        self.mouse = FakeMouse(self)

    def set_default_timeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

    async def route(self, pattern: str, handler: Any) -> None:
        self.routes.append((pattern, handler))

    async def content(self) -> str:
        if self.content_error:
            raise RuntimeError("content unavailable")
        return self.html

    async def goto(self, url: str, **kwargs: Any) -> Any:
        self.goto_calls.append({"url": url, **kwargs})
        if self.goto_error is not None:
            raise self.goto_error
        self.url = self.goto_redirect or url
        return self.goto_response

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    async def wait_for_load_state(self, state: str, **kwargs: Any) -> None:
        self.actions.append(f"load:{state}")

    async def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(ms)

    async def go_back(self) -> None:
        self.actions.append("back")

    async def go_forward(self) -> None:
        self.actions.append("forward")

    async def reload(self) -> None:
        self.actions.append("reload")

    async def close(self) -> None:
        self.closed = True


class FakeResponse:
    def __init__(self, status: int = 200, url: str = "https://example.com/", method: str = "GET") -> None:
        self.status = status
        self.url = url
        self.request = types.SimpleNamespace(method=method, resource_type="document")


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.handlers: dict[str, Any] = {}
        self.closed = False
        self.new_page_calls = 0

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def new_page(self) -> FakePage:
        self.new_page_calls += 1
        return self.page

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.closed = False
        self.new_context_kwargs: dict[str, Any] = {}

    async def new_context(self, **kwargs: Any) -> FakeContext:
        self.new_context_kwargs = kwargs
        return self.context

    async def close(self) -> None:
        self.closed = True


class FakeChromium:
    def __init__(self, browser: FakeBrowser, *, launch_error: Exception | None = None) -> None:
        self.browser = browser
        self.launch_error = launch_error
        self.launch_kwargs: dict[str, Any] = {}

    async def launch(self, **kwargs: Any) -> FakeBrowser:
        self.launch_kwargs = kwargs
        if self.launch_error is not None:
            raise self.launch_error
        return self.browser


class FakePW:
    def __init__(self, chromium: FakeChromium, *, stop_error: bool = False) -> None:
        self.chromium = chromium
        self.stopped = False
        self.stop_error = stop_error

    async def stop(self) -> None:
        self.stopped = True
        if self.stop_error:
            raise RuntimeError("stop failed")


class FakeAsyncPlaywright:
    def __init__(self, pw: FakePW) -> None:
        self.pw = pw

    async def start(self) -> FakePW:
        return self.pw


def _install_fake_playwright(
    monkeypatch, page: FakePage, **kwargs: Any
) -> tuple[FakePW, FakeBrowser, FakeContext, FakeChromium]:
    context = FakeContext(page)
    browser = FakeBrowser(context)
    chromium = FakeChromium(browser, launch_error=kwargs.get("launch_error"))
    pw = FakePW(chromium, stop_error=kwargs.get("stop_error", False))
    module = types.ModuleType("playwright.async_api")
    module.async_playwright = lambda: FakeAsyncPlaywright(pw)  # type: ignore[attr-defined]
    package = types.ModuleType("playwright")
    package.async_api = module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", module)
    return pw, browser, context, chromium


async def _started_driver(tmp_path, monkeypatch, page: FakePage | None = None, **kwargs: Any):
    page = page or FakePage()
    pw, browser, context, chromium = _install_fake_playwright(monkeypatch, page, **kwargs)
    driver = PlaywrightDriver(_settings(tmp_path), _policy())
    await driver.start()
    return driver, page, pw, browser, context, chromium


async def test_playwright_start_tabs_and_network_capture(tmp_path, monkeypatch):
    driver, page, pw, browser, context, chromium = await _started_driver(tmp_path, monkeypatch)
    assert driver.name == "playwright"
    assert driver.rendered is True
    assert driver.page is page
    assert driver.tabs() == ["https://example.com/"]
    assert page.timeouts == [20000.0]
    assert chromium.launch_kwargs["headless"] is True
    assert browser.new_context_kwargs["java_script_enabled"] is True
    assert context.new_page_calls == 1

    # Calling start again is a no-op while the browser is open.
    await driver.start()
    assert context.new_page_calls == 1

    # Route handler: non-http aborted, media aborted, scripts continued.
    assert page.routes and page.routes[0][0] == "**/*"
    handler = page.routes[0][1]

    class FakeRoute:
        def __init__(self, url: str, resource_type: str = "document") -> None:
            self.request = types.SimpleNamespace(url=url, resource_type=resource_type)
            self.aborted = 0
            self.continued = 0

        async def abort(self) -> None:
            self.aborted += 1

        async def continue_(self) -> None:
            self.continued += 1

    ftp_route = FakeRoute("ftp://example.com/x")
    await handler(ftp_route)
    assert ftp_route.aborted == 1
    image_route = FakeRoute("https://example.com/logo.png", "image")
    await handler(image_route)
    assert image_route.aborted == 1
    script_route = FakeRoute("https://example.com/app.js", "script")
    await handler(script_route)
    assert script_route.continued == 1

    class RaisingRoute:
        def __init__(self) -> None:
            self.aborted = 0

        @property
        def request(self) -> Any:
            raise AttributeError("no request")

        async def abort(self) -> None:
            self.aborted += 1

    broken = RaisingRoute()
    await handler(broken)
    assert broken.aborted == 1

    # Console handler: errors only, capped at 20 entries, non-errors ignored.
    console = context.handlers["console"]
    for i in range(25):
        console(types.SimpleNamespace(type="error", text=f"err-{i}"))
    console(types.SimpleNamespace(type="log", text="ignored"))
    console(types.SimpleNamespace(type="error", text=""))
    console(object())  # getattr fallbacks + exception path
    assert len(driver._console) == 20
    assert driver._console[0] == "err-5"
    assert driver._console[-1] == "err-24"

    # Request/response handlers correlate timings and fail safely.
    on_request = context.handlers["request"]
    on_response = context.handlers["response"]
    on_failed = context.handlers["requestfailed"]
    request = types.SimpleNamespace(url="https://example.com/a", method="GET", resource_type="document")
    on_request(request)
    on_response(FakeResponse(200, url="https://example.com/a"))
    assert driver._requests[-1].status == 200
    assert driver._requests[-1].ok is True
    assert driver._requests[-1].ms is not None
    on_response(FakeResponse(404, url="https://example.com/missing", method="POST"))
    assert driver._requests[-1].ok is False
    assert driver._requests[-1].method == "POST"
    on_response(types.SimpleNamespace())  # malformed response: swallowed
    on_failed(types.SimpleNamespace(url="https://example.com/fail", failure="timeout"))
    assert driver._requests[-1].error == "timeout"
    on_failed(types.SimpleNamespace(url="https://example.com/fail2"))
    on_failed(object())
    assert len(driver.requests) >= 4
    # Returned list is a copy, not the live log.
    driver.requests.clear()
    assert driver._requests

    await driver.close()
    assert page.closed and context.closed and browser.closed and pw.stopped
    assert driver._pages == []
    assert driver._context is None and driver._browser is None and driver._pw is None


async def test_playwright_start_launch_failure_stops_playwright(tmp_path, monkeypatch):
    page = FakePage()
    pw, _browser, _context, _chromium = _install_fake_playwright(
        monkeypatch, page, launch_error=RuntimeError("no chromium binary")
    )
    driver = PlaywrightDriver(_settings(tmp_path), _policy())
    with pytest.raises(DriverUnavailable, match="chromium launch failed"):
        await driver.start()
    assert pw.stopped is True
    assert driver._pw is None
    assert driver._browser is None


async def test_playwright_goto_and_snapshot(tmp_path, monkeypatch):
    driver, page, *_ = await _started_driver(tmp_path, monkeypatch)
    page.goto_redirect = "https://example.com/landed"
    snap, final = await driver.goto("https://example.com/start", wait_ms=500)
    assert final == "https://example.com/landed"
    assert snap.status == 200
    assert snap.rendered is True
    assert snap.title == "Hello Page"
    assert page.waits[-1] == 500
    assert page.goto_calls[-1]["wait_until"] == "domcontentloaded"

    # wait_ms is capped at 10 seconds and the default settle is 350ms.
    page.goto_response = None
    snap, final = await driver.goto("https://example.com/start", wait_ms=60000)
    assert snap.status is None
    assert page.waits[-1] == 10000
    await driver.goto("https://example.com/start")
    assert page.waits[-1] == 350

    # Snapshot reads _weblens_response when present.
    page._weblens_response = FakeResponse(503)
    snap = await driver.snapshot(max_tokens=400)
    assert snap.status == 503
    assert "http_503" in snap.warnings
    assert driver._last_tokens == 400
    page._weblens_response = None

    # Empty content becomes a blank rendered snapshot.
    page.html = ""
    blank = await driver.snapshot(max_tokens=200)
    assert blank.kind == "blank"
    assert blank.rendered is True
    page.content_error = True
    blank2 = await driver.snapshot(max_tokens=200)
    assert blank2.kind == "blank"
    page.content_error = False
    page.html = HTML

    page.goto_error = RuntimeError("nav crashed")
    with pytest.raises(DriverUnavailable, match="navigation failed"):
        await driver.goto("https://example.com/x")
    page.goto_error = None

    page.goto_redirect = "https://evil.invalid/"
    with pytest.raises(BlockedURLError):
        await driver.goto("https://example.com/x")


async def test_playwright_act_navigation_and_read(tmp_path, monkeypatch):
    driver, page, *_ = await _started_driver(tmp_path, monkeypatch)
    nav = await driver.act("navigate", url="https://example.com/page", wait_ms=10)
    assert nav.action == "navigate"
    assert nav.url == "https://example.com/page"
    assert nav.status == 200
    assert nav.snapshot is not None

    read = await driver.act("read", max_tokens=250)
    assert read.action == "read"
    assert read.url == "https://example.com/page"
    assert read.title == "Hello Page"
    extracted = await driver.act("extract")
    assert extracted.action == "read"

    # _resolve accepts an element ref or a raw CSS selector.
    from weblens.agent_browser.snapshot import build_snapshot

    expected = build_snapshot(HTML, "https://example.com/page", max_tokens=1200)
    clicked = await driver.act("click", ref="e1", wait_ms=50)
    assert clicked.action == "click"
    assert page.locator_calls[-1][1] == "click"
    assert page.locator_calls[-1][0] == expected.elements[0].selector
    assert page.waits[-1] == 50
    selector_click = await driver.act("click", selector=".button")
    assert selector_click.action == "click"
    assert page.locator_calls[-1][0] == ".button"

    # A second ref resolves through the snapshot's selector; unknown is rejected.
    await driver.act("click", ref="e2")
    assert page.locator_calls[-1][0] == expected.elements[1].selector
    with pytest.raises(DriverUnavailable, match="unknown element ref"):
        await driver.act("click", ref="e999")

    pressed = await driver.act("press", selector="#input", key="Tab")
    assert pressed.action == "press"
    assert page.locator_calls[-1] == ("#input", "press", {"key": "Tab"})

    with pytest.raises(DriverUnavailable, match="unsupported action"):
        await driver.act("teleport")


async def test_playwright_act_form_controls_and_navigation_actions(tmp_path, monkeypatch):
    driver, page, *_ = await _started_driver(tmp_path, monkeypatch)

    typed = await driver.act("type", selector="#email", text="me@example.com")
    assert typed.action == "type"
    assert ("#email", "fill", {"value": ""}) in page.locator_calls
    assert page.locator_calls[-1][1] == "type"
    assert page.locator_calls[-1][2]["text"] == "me@example.com"

    fill_count = sum(1 for call in page.locator_calls if call[1] == "fill")
    submitted = await driver.act("type", selector="#email", text="again", clear=False, submit=True, wait_ms=25)
    assert submitted.action == "type"
    assert page.waits[-1] == 25
    assert sum(1 for call in page.locator_calls if call[1] == "fill") == fill_count
    assert page.locator_calls[-2][1] == "type"
    assert page.locator_calls[-1] == ("#email", "press", {"key": "Enter"})

    await driver.act("press", key="Escape")
    assert page.keyboard_presses[-1] == "Escape"

    await driver.act("select", selector="#country", value="France")
    assert page.locator_calls[-1][1] == "select_option"
    await driver.act("select", selector="#country2", label="United Kingdom", value=None)
    assert page.locator_calls[-1][1] == "select_option"

    scrolled = await driver.act("scroll", amount=1200)
    assert scrolled.action == "scroll"
    assert page.wheels[-1] == (0, 1200)
    await driver.act("scroll")
    assert page.wheels[-1] == (0, 800)
    assert page.waits[-1] == 250

    hovered = await driver.act("hover", selector="#menu")
    assert hovered.action == "hover"
    assert page.locator_calls[-1][1] == "hover"
    assert page.waits[-1] == 200

    waited = await driver.act("wait")
    assert waited.action == "wait"
    assert page.waits[-1] == 1000
    await driver.act("wait", wait_ms=40)
    assert page.waits[-1] == 40

    for action in ("back", "forward", "reload"):
        result = await driver.act(action)
        assert result.action == action
    assert page.actions[-6:] == [
        "back",
        "load:domcontentloaded",
        "forward",
        "load:domcontentloaded",
        "reload",
        "load:domcontentloaded",
    ]
    assert page.waits[-1] == 350

    submit_with_target = await driver.act("submit", ref="e1")
    assert submit_with_target.action == "submit"
    assert page.locator_calls[-1] == (page.locator_calls[-1][0], "press", {"key": "Enter"})

    await driver.act("submit", wait_ms=15)
    assert page.keyboard_presses[-1] == "Enter"
    assert page.waits[-1] == 15

    # Errors that are not suppressed bubble to the caller.
    page.fail_locator_press = True
    with pytest.raises(RuntimeError, match="press failed"):
        await driver.act("press", selector="#input", key="Enter")
    with pytest.raises(RuntimeError, match="press failed"):
        await driver.act("submit", ref="e1")


async def test_playwright_tabs_and_close_tab(tmp_path, monkeypatch):
    driver, page, *_ = await _started_driver(tmp_path, monkeypatch)
    second = FakePage(url="https://example.com/two")
    assert driver._context is not None
    driver._context.page = second  # new_page returns the next page

    await driver._new_page()
    assert driver._active == 1
    assert driver.tabs() == ["https://example.com/", "https://example.com/two"]

    listing = await driver.act("tabs")
    assert listing.action == "tabs"
    assert listing.detail == "2 tabs"
    assert listing.warnings == ["https://example.com/", "https://example.com/two"]

    closed = await driver.act("close_tab")
    assert closed.action == "close_tab"
    assert second.closed is True
    assert driver._active == 0
    assert driver.tabs() == ["https://example.com/"]

    # Closing the last remaining tab does not remove it.
    only = await driver.act("close_tab")
    assert only.action == "close_tab"
    assert len(driver._pages) == 1
    assert page.closed is False


def test_playwright_handlers_swallow_malformed_events(tmp_path):
    page = FakePage()
    driver = PlaywrightDriver(_settings(tmp_path), _policy())
    driver._pages = [page]

    class BadMsg:
        @property
        def type(self) -> str:
            raise RuntimeError("boom")

    class BadFailedRequest:
        @property
        def url(self) -> str:
            raise RuntimeError("boom")

    driver._on_console(BadMsg())
    driver._on_request_failed(BadFailedRequest())
    assert driver._console == []
    assert driver._requests == []


async def test_playwright_close_suppresses_backend_errors(tmp_path, monkeypatch):
    driver, page, pw, browser, context, _chromium = await _started_driver(tmp_path, monkeypatch, stop_error=True)

    async def explode() -> None:
        raise RuntimeError("close failed")

    page.close = explode  # type: ignore[method-assign]
    context.close = explode  # type: ignore[method-assign]
    browser.close = explode  # type: ignore[method-assign]
    await driver.close()
    assert driver._pages == []
    assert driver._context is None
    assert driver._browser is None
    assert driver._pw is None
    assert pw.stopped is True


# --- BrowserSession with real HttpDriver ---------------------------------------


async def test_session_navigate_read_and_state(tmp_path):
    policy = _policy()
    fetcher = FakeFetcher(_response("https://example.com/old", final_url="https://example.com/new"))
    session = BrowserSession("sess-1", _settings(tmp_path), fetcher, policy, prefer_browser=False)
    assert session.backend == "unopened"
    assert session.rendered is False
    assert session.requests == []
    state = session.state()
    assert state.session_id == "sess-1"
    assert state.tabs == 1
    assert state.url == ""
    assert state.rendered is False
    assert state.allowed_domains == ["example.com"]
    assert state.requests == 0

    result = await session.navigate("https://example.com/start")
    assert result.action == "navigate"
    assert result.url == "https://example.com/new"
    assert result.title == "Hello Page"
    assert result.status == 200
    assert result.snapshot is not None
    assert session.backend == "http"
    assert session.rendered is False
    assert session.state().url == "https://example.com/new"
    assert session.state().tabs == 1
    assert session.history[-1]["action"] == "navigate"
    assert session.history[-1]["ok"] is True

    snap = await session.snapshot(max_tokens=200)
    assert snap.title == "Hello Page"

    acted = await session.act("read", max_tokens=150)
    assert acted.action == "read"
    assert acted.ok is True
    assert session.history[-1]["action"] == "read"

    nav_act = await session.act("navigate", url="https://example.com/again", max_tokens=500)
    assert nav_act.action == "navigate"
    assert nav_act.title == "Hello Page"
    assert session.state().url == "https://example.com/new"

    await session.close()
    await session.close()  # idempotent
    assert session._driver is None
    assert session.backend == "unopened"
    assert session.rendered is False
    assert session.requests == []


async def test_session_navigate_blocked_and_fetch_failure(tmp_path):
    policy = _policy()
    session = BrowserSession("sess-2", _settings(tmp_path), FakeFetcher(), policy, prefer_browser=False)
    with pytest.raises(BlockedURLError):
        await session.navigate("http://evil.invalid/")

    failing = BrowserSession(
        "sess-3", _settings(tmp_path), FakeFetcher(FetchError("boom")), policy, prefer_browser=False
    )
    result = await failing.navigate("https://example.com/down")
    assert result.ok is False
    assert "fetch failed" in result.detail
    assert failing._url == ""
    assert failing.backend == "http"
    await failing.close()

    with pytest.raises(WebLensError, match="no page is open"):
        await session.snapshot()


class FakeDriver:
    name = "fake"
    rendered = True

    def __init__(self, *, html: str = HTML, action_error: Exception | None = None) -> None:
        self.url = "https://example.com/page"
        self.html = html
        self.action_error = action_error
        self.goto_error: Exception | None = None
        self.tabs_error = False
        self.snapshot_calls = 0
        self.snapshot_error: Exception | None = None
        self.acts: list[tuple[str, dict[str, Any]]] = []
        self.closed = False
        self._console = ["e1", "e2", "e3", "e4", "e5", "e6", "e7"]

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    async def goto(self, url: str, *, wait_ms: int = 0):
        if self.goto_error is not None:
            raise self.goto_error
        self.url = url
        return await self.snapshot(max_tokens=1200), url

    async def snapshot(self, *, max_tokens: int):
        from weblens.agent_browser.snapshot import build_snapshot

        self.snapshot_calls += 1
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return build_snapshot(self.html, self.url, status=200, max_tokens=max_tokens, rendered=True)

    async def act(self, action: str, **kwargs: Any):
        from weblens.agent_browser.models import ActionResult

        self.acts.append((action, kwargs))
        if self.action_error is not None:
            raise self.action_error
        snap = await self.snapshot(max_tokens=int(kwargs.get("max_tokens") or 1200))
        return ActionResult(action=action, url=self.url, title=snap.title, snapshot=snap)  # type: ignore[arg-type]

    def tabs(self) -> list[str]:
        if self.tabs_error:
            raise RuntimeError("tabs broken")
        return [self.url]

    @property
    def requests(self):
        return []


async def test_session_act_policy_approval_and_errors(tmp_path):
    policy = _policy(allow_mutation=False)
    session = BrowserSession("sess-act", _settings(tmp_path), FakeFetcher(), policy, prefer_browser=False)
    fake = FakeDriver()
    session._driver = fake

    approval = await session.act("click", name="Buy now", href="https://example.com/checkout")
    assert approval.ok is False
    assert approval.warnings == ["mutation_requires_approval"]
    assert fake.acts == []

    submit_approval = await session.act("submit", input_type="submit", selector="#form")
    assert submit_approval.ok is False
    assert submit_approval.warnings == ["mutation_requires_approval"]
    assert fake.acts == []

    with pytest.raises(BlockedURLError):
        await session.act("teleport")

    missing_url = await session.act("navigate")
    assert missing_url.ok is False
    assert "requires a url" in missing_url.detail

    ok = await session.act("click", ref="e1", selector="#btn", max_tokens=300)
    assert ok.ok is True
    assert ok.console_errors == ["e3", "e4", "e5", "e6", "e7"]
    action_name, kwargs = fake.acts[-1]
    assert action_name == "click"
    assert "max_tokens" not in kwargs
    assert session.history[-1]["target"] == "e1"

    # DriverUnavailable becomes an ActionResult failure, not an exception.
    fake.action_error = DriverUnavailable("nope")
    failed = await session.act("click", ref="e2")
    assert failed.ok is False
    assert failed.detail == "nope"

    fake.action_error = ValueError("bad value")
    crashed = await session.act("click", ref="e3")
    assert crashed.ok is False
    assert crashed.detail == "ValueError: bad value"

    fake.action_error = None
    fake.goto_error = DriverUnavailable("goto failed")
    nav_failed = await session.act("navigate", url="https://example.com/x")
    assert nav_failed.ok is False
    assert nav_failed.detail == "goto failed"

    # state() tolerates a driver whose tabs() raises.
    fake.tabs_error = True
    assert session.state().tabs == 1

    await session.close()
    assert fake.closed is True


async def test_session_refit_console_and_history_limits(tmp_path):
    policy = _policy()
    session = BrowserSession("sess-refit", _settings(tmp_path), FakeFetcher(), policy, prefer_browser=False)
    fake = FakeDriver()
    session._driver = fake

    # Snapshot already under budget: no refit.
    small = PageSnapshot(url="https://example.com/", text="short", tokens=5)
    before = fake.snapshot_calls
    assert await session._refit(small, 100) is small
    assert fake.snapshot_calls == before

    # max_tokens <= 0 never rebuilds.
    assert await session._refit(small, 0) is small
    assert await session._refit(small, -5) is small

    # Over budget: asks the driver for a fresh snapshot at the new budget.
    big = PageSnapshot(url="https://example.com/", text="x " * 600, tokens=900)
    refit = await session._refit(big, 120)
    assert fake.snapshot_calls == before + 1
    assert refit is not big
    assert refit.tokens <= 900

    # Refit failure returns the original snapshot.
    fake.snapshot_error = RuntimeError("snapshot failed")
    assert await session._refit(big, 120) is big
    fake.snapshot_error = None

    # Console errors come from the driver, capped to the last five.
    session._driver = None
    assert session._console_errors() == []
    session._driver = fake
    assert session._console_errors() == ["e3", "e4", "e5", "e6", "e7"]

    # History trims targets and keeps at most 50 entries.
    long_target = "t" * 500
    for _ in range(60):
        session._record("click", long_target, True, "https://example.com/")
    history = session.history
    assert len(history) == 50
    assert len(history[0]["target"]) == 200
    assert all(item["ok"] for item in history)


async def test_session_snapshot_result_refit_and_default_url(tmp_path):
    policy = _policy()
    session = BrowserSession("sess-snap", _settings(tmp_path), FakeFetcher(), policy, prefer_browser=False)
    fake = FakeDriver()
    session._driver = fake
    session._url = "https://example.com/existing"

    result = await session.act("click", ref="e1", max_tokens=100)
    assert result.snapshot is not None
    session._url = "https://example.com/existing"

    # A result without a snapshot is passed through without refitting.
    from weblens.agent_browser.models import ActionResult

    async def no_snapshot_act(action: str, **kwargs: Any) -> ActionResult:
        return ActionResult(action=action, url="", ok=True)

    fake.act = no_snapshot_act  # type: ignore[method-assign]
    before = fake.snapshot_calls
    bare = await session.act("scroll")
    assert bare.snapshot is None
    assert fake.snapshot_calls == before
    assert bare.console_errors == ["e3", "e4", "e5", "e6", "e7"]
    assert session.history[-1]["url"] == "https://example.com/existing"


async def test_session_evidence_add_and_ranking(tmp_path):
    policy = _policy()
    session = BrowserSession("sess-ev", _settings(tmp_path), FakeFetcher(), policy, prefer_browser=False)

    empty = PageSnapshot(url="https://example.com/a", title="A", text="")
    session.add_evidence(empty, query="alpha")
    assert session.evidence == []

    snap = PageSnapshot(
        url="https://example.com/a",
        title="A",
        text="Alpha beta gamma. Delta epsilon. Alpha gamma together. " + "Z" * 500,
    )
    session.add_evidence(snap, query="alpha gamma", limit=2)
    evidence = session.evidence
    assert len(evidence) == 2
    assert evidence[0]["url"] == "https://example.com/a"
    assert "Alpha" in evidence[0]["text"]
    assert evidence[0]["fetched_at"].endswith("Z")
    assert session.evidence is not evidence

    # Filling beyond _MAX_EVIDENCE evicts the oldest entries.
    for _ in range(6):
        session.add_evidence(snap, query="alpha", limit=3)
    assert len(session.evidence) == 12

    # Whitespace-only text yields no passages.
    assert _rank_passages("   \n\t ", "q") == []

    # No query terms keeps document order and deduplicates clipped prefixes.
    long_a = "A" * 500 + "!"
    long_b = "A" * 500 + "?"
    passages = _rank_passages(f"{long_a} {long_b}", "", limit=3, window=50)
    assert passages == ["A" * 50]

    # Sentences longer than the window are clipped, duplicate outputs dropped.
    clipped = _rank_passages("One. Two. Three.", "two", limit=5)
    assert clipped[0] == "Two."
    assert _split_sentences("One! Two?\nThree") == ["One!", "Two?", "Three"]

    # add_evidence defers to ranking and stores plain snapshot-like objects.
    class RawSnapshot:
        url = "https://example.com/raw"
        title = "Raw"
        text = "First sentence here. Second sentence here."

    session2 = BrowserSession("sess-ev2", _settings(tmp_path), FakeFetcher(), policy, prefer_browser=False)
    session2.add_evidence(RawSnapshot(), query="second", limit=1)  # type: ignore[arg-type]
    assert session2.evidence[0]["text"] == "Second sentence here."


# --- extraction and policy gaps -------------------------------------------------


def test_extraction_engine_and_result_serialisation():
    engine = ExtractionEngine(max_tokens=400, max_elements=2, mutating=True, requires_approval=True)
    html = "<html><body>" + "".join(f'<a href="/p{i}">Link {i}</a>' for i in range(10)) + "</body></html>"
    outcome = engine.extract(html, "https://example.com/", status=201, rendered=False)
    assert isinstance(outcome, ExtractionResult)
    assert outcome.mutating is True
    assert outcome.requires_approval is True
    assert outcome.max_pages is None
    assert outcome.result.rendered is False
    assert outcome.result.status == 201
    assert len(outcome.result.elements) == 2

    payload = outcome.as_dict()
    assert payload["mutating"] is True
    assert payload["requires_approval"] is True
    assert payload["max_pages"] is None
    assert payload["result"]["url"] == "https://example.com/"

    plain = ExtractionResult({"url": "https://example.com/x", "text": "hi"})  # type: ignore[arg-type]
    assert plain.as_dict()["result"] == {"url": "https://example.com/x", "text": "hi"}


def test_policy_scope_edge_cases_and_validation():
    policy = ActionPolicy(allowed_domains=["", "example.com", "sub.test.org"], allow_private=True)
    assert policy.check_url("https://example.com/a").allowed is True
    assert policy.check_url("https://deep.example.com/a").allowed is True
    assert policy.check_url("https://example.co.uk/a").allowed is False

    no_scope = ActionPolicy(allow_private=True)
    assert no_scope.check_url("https://anywhere.example.net/").allowed is True

    apex = ActionPolicy(allowed_domains=["www.example.com"], allow_private=True)
    assert apex.check_url("https://www.example.com/").allowed is True
    assert apex.check_url("https://example.com/").allowed is True
    assert apex.check_url("https://api.example.com/").allowed is True
    assert apex.check_url("https://example.org/").allowed is False

    bad = ActionPolicy(allow_private=True)
    assert bad.check_url("http://[::1").reason == "unparseable_url"
    assert bad.check_url("ftp://example.com/").reason == "scheme_not_allowed:ftp"
    assert bad.check_url("https:///path").reason == "missing_host"
    assert bad.check_url("https://example.com:22/").reason == "port_not_allowed:22"
    assert bad.check_url("https://localhost.localdomain/").reason == "blocked_host"
    assert bad.check_url("https://intranet.local/").reason == "blocked_host_suffix"

    private = ActionPolicy(allow_private=False, allowed_domains=["example.com"])
    assert private.check_url("https://10.0.0.1/").reason == "private_address"
    assert private.check_url("https://[::1]/").reason == "private_address"
    assert private.check_url("https://127.0.0.1/").reason == "private_address"

    out_of_scope = ActionPolicy(allow_private=True, allowed_domains=["example.com"])
    assert out_of_scope.check_url("https://example.net/").reason == "out_of_scope:example.net"

    assert no_scope.check_action("press", target_name="Enter").requires_approval is True
    assert no_scope.check_action("press", target_name="Escape").requires_approval is False
    assert no_scope.check_action("select").reason == "input"
    assert no_scope.check_action("click", target_name="Submit order").requires_approval is True
    mutate_ok = ActionPolicy(allow_private=True, allow_mutation=True)
    decision = mutate_ok.check_action("click", target_name="Buy now")
    assert decision.allowed is True
    assert decision.mutating is True
    assert decision.requires_approval is False
    assert decision.reason == "mutating_allowed"
    assert mutate_ok.check_action("click", target_name="Submit", input_type="submit").mutating is True
    unknown = mutate_ok.check_action("teleport")
    assert unknown.allowed is False
    assert unknown.reason == "unknown_action:teleport"

    with pytest.raises(BlockedURLError):
        mutate_ok.guard_url("ftp://example.com/")
    mutate_ok.guard_url("https://example.com/")


def test_policy_private_resolution_and_blocked_ips(monkeypatch):
    policy = ActionPolicy(allowed_domains=["example.com"], allow_private=False)
    assert policy._private_reason("localhost") == "private_address"
    assert policy._public_ip(ipaddress.ip_address("93.184.216.34")) is True
    # Metadata IPs that Python does not classify as private hit the explicit deny set.
    assert policy._public_ip(ipaddress.ip_address("168.63.129.16")) is False
    assert policy._public_ip(ipaddress.ip_address("100.100.100.200")) is False

    def mixed_addrinfo(host: str, port: Any, **kwargs: Any):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        ]

    def private_addrinfo(host: str, port: Any, **kwargs: Any):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", mixed_addrinfo)
    assert policy._private_reason("public.example") == ""

    monkeypatch.setattr(socket, "getaddrinfo", private_addrinfo)
    assert policy._private_reason("internal.example") == "private_address"
    assert policy.check_url("https://internal.example/").reason == "private_address"

    def failing_addrinfo(host: str, port: Any, **kwargs: Any):
        raise OSError("dns unavailable")

    monkeypatch.setattr(socket, "getaddrinfo", failing_addrinfo)
    assert policy._private_reason("unknown.example") == ""
    assert policy.check_url("https://example.com/").allowed is True
    assert policy.check_url("https://other.example/").reason == "out_of_scope:other.example"

    with pytest.raises(BlockedURLError, match="navigation blocked: out_of_scope"):
        policy.guard_url("https://other.example/")
    assert policy.guard_url("https://example.com/") is None


# --- snapshot gaps --------------------------------------------------------------


def test_snapshot_selector_and_role_edge_cases():
    root = lxml_html.fragment_fromstring("<a href='/x'>Root</a>")
    detached = root if root.tag == "a" else root.find(".//a")
    assert detached is not None
    parent = detached.getparent()
    if parent is not None:
        parent.remove(detached)
    assert snapshot_module._selector_for(detached) == "a"

    class FakeNode:
        def __init__(self, tag: str, children: list[Any] | None = None, parent: Any = None) -> None:
            self.tag = tag
            self._children = children or []
            self._parent = parent

        def get(self, key: str, default: Any = None) -> Any:
            return default

        def getparent(self) -> Any:
            return self._parent

        def __iter__(self):
            return iter(self._children)

    wrapper = FakeNode("div")
    sibling_one = FakeNode("a", parent=wrapper)
    sibling_two = FakeNode("a", parent=wrapper)
    wrapper._children = [sibling_one, sibling_two]
    orphan = FakeNode("a", parent=wrapper)
    assert snapshot_module._selector_for(orphan) == "div > a:nth-of-type(1)"  # type: ignore[arg-type]

    plain_anchor = lxml_html.fromstring("<a>Plain anchor text</a>")
    assert snapshot_module._role_for(plain_anchor) == "other"
    hidden_attr = lxml_html.fromstring("<div hidden><a href='/x'>Hidden</a></div>")
    assert snapshot_module._is_hidden(hidden_attr) is True
    aria_hidden = lxml_html.fromstring("<div aria-hidden='true'><p>Stick</p></div>")
    assert snapshot_module._is_hidden(aria_hidden) is True
    assert snapshot_module._kind_for(PageSnapshot()) == "blank"
    assert snapshot_module._kind_for(PageSnapshot(text="text", status=404)) == "error"


def test_snapshot_hidden_headings_base_and_kinds():
    html = (
        "<html><head><title>Kinds</title><base href='https://cdn.example.com/base/'></head>"
        "<body>"
        "<h1 hidden>Hidden heading</h1>"
        "<h1>Visible heading</h1>"
        "<div aria-hidden='true'><a href='/skip'>Skipped link</a></div>"
        "<a href='page'>Relative</a>"
        "<button></button>"
        "<!-- comment -->"
        "<input type='search' name='q'>"
        "</body></html>"
    )
    snap = build_snapshot(html, "https://example.com/", max_tokens=2000)
    assert snap.headings == ["Visible heading"]
    assert snap.kind == "search"
    links = [e for e in snap.elements if e.role == "link"]
    assert links and links[0].href == "https://cdn.example.com/base/page"
    assert all(e.role != "button" for e in snap.elements)

    many = "".join(f"<h2>Heading {i}</h2>" for i in range(15))
    headings = snapshot_module._heading_list(lxml_html.fromstring(f"<html><body>{many}</body></html>"))
    assert len(headings) == 12

    rows = "".join(f"<a href='/p{i}'>Item {i}</a>" for i in range(61))
    app = build_snapshot(f"<html><body>{rows}</body></html>", "https://example.com/", max_tokens=5000)
    assert len(app.elements) == 61
    assert app.kind == "app"

    server_error = build_snapshot("<html><body><p>Oops</p></body></html>", "https://example.com/", status=503)
    assert server_error.kind == "error"
    assert "http_503" in server_error.warnings

    error = snapshot_for_error("https://example.com/", "bad gateway")
    assert error.kind == "error"
    assert error.warnings == ["bad gateway"]


def test_snapshot_redacts_secret_fields():
    html = (
        "<html><body><form>"
        "<input type='password' name='pw' value='hunter2'>"
        "<input type='text' name='api_key' value='sk-secret'>"
        "<input type='text' name='code' autocomplete='one-time-code' value='123456'>"
        "<input type='email' name='contact' value='me@example.com'>"
        "</form></body></html>"
    )
    snap = build_snapshot(html, "https://example.com/")
    by_name = {e.name: e for e in snap.elements}
    assert by_name["pw"].value == "REDACTED"
    assert by_name["api_key"].value == "REDACTED"
    assert by_name["code"].value == "REDACTED"
    assert by_name["contact"].value == "me@example.com"


def test_snapshot_extract_fallback_and_unparseable(monkeypatch):
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("extract failed")

    monkeypatch.setattr("weblens.extract.html.extract_html", boom)
    snap = build_snapshot(
        "<html><body><main><p>Fallback body text here.</p></main></body></html>",
        "https://example.com/",
    )
    assert "Fallback body text here." in snap.text

    fragment = lxml_html.fromstring("<p>Fragment only text.</p>")
    text, truncated = snapshot_module._main_text(fragment, "https://example.com/", 0)
    assert "Fragment only text." in text
    assert truncated is False

    def broken_fromstring(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("bad html")

    monkeypatch.setattr(snapshot_module.lxml_html, "fromstring", broken_fromstring)
    bad = build_snapshot("<html><body>anything</body></html>", "https://example.com/")
    assert bad.kind == "document"
    assert bad.warnings == ["unparseable_html:ValueError"]
    assert bad.text == ""
