"""Tests for WebLens' own static engine, backend selection and CDP guardrails.

The native engine is exercised through an ``httpx.MockTransport`` so every
branch - redirect hops, allowlist, adblock, challenge detection, refusal of
interactive actions - runs without a network or a browser.
"""

from __future__ import annotations

import json

import httpx
import pytest

from weblens.browser.cdp import CDPEngine, cdp_endpoint_error, validate_cdp_url
from weblens.browser.engine import (
    ActionKind,
    BrowserEngine,
    build_browser_adapter,
)
from weblens.browser.native import NativeEngine, NativePage
from weblens.config import Settings
from weblens.errors import BlockedURLError, BrowserActionRejected, BrowserDomainBlocked, FetchError

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <title>Example article</title>
  <meta name="description" content="A short description">
  <link rel="canonical" href="https://example.com/canonical">
</head>
<body>
  <h1>Main heading</h1>
  <a href="/next">Next page</a>
  <p>Some readable body text about examples.</p>
</body>
</html>
"""


def _settings(**extra) -> Settings:
    defaults = dict(
        allow_browser=True,
        browser_agent_enabled=True,
        cache_enabled=False,
        search_providers="ddg",
        browser_timeout_s=5.0,
        browser_adblock_enabled=False,
    )
    defaults.update(extra)
    return Settings(**defaults)


def _engine(handler, **extra) -> NativeEngine:
    engine = NativeEngine(_settings(**extra))
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return engine


# --- backend selection ----------------------------------------------------------


def test_build_browser_adapter_selects_backend() -> None:
    assert isinstance(build_browser_adapter(_settings(browser_backend="native")), NativeEngine)
    assert isinstance(build_browser_adapter(_settings(browser_backend="chromium")), BrowserEngine)
    with pytest.raises(ValueError):
        build_browser_adapter(_settings(browser_backend="cdp", browser_cdp_url="http://10.0.0.5:9222"))


def test_build_browser_adapter_cdp_accepts_loopback() -> None:
    engine = build_browser_adapter(_settings(browser_backend="cdp", browser_cdp_url="http://127.0.0.1:9222"))
    assert isinstance(engine, CDPEngine)
    assert engine.capabilities()["engine"] == "cdp"
    assert engine.diagnostics()["cdp_url"] == "http://127.0.0.1:9222"


def test_build_browser_adapter_devtools_is_owned_and_playwright_free() -> None:
    from weblens.browser.devtools_engine import DevToolsEngine

    engine = build_browser_adapter(_settings(browser_backend="devtools"))
    assert isinstance(engine, DevToolsEngine)
    caps = engine.capabilities()
    assert caps["engine"] == "devtools"
    assert caps["javascript"] is True
    assert caps["playwright"] is False


def test_readiness_native_needs_no_playwright_or_chromium(tmp_path) -> None:
    from weblens.browser.readiness import collect_browser_readiness

    snap = collect_browser_readiness(
        _settings(browser_backend="native", browser_temp_dir=str(tmp_path)),
        playwright_available=False,
        chromium_ready=False,
    )
    engine = snap["engine"]
    assert engine["backend"] == "native"
    assert engine["needs_playwright"] is False
    assert engine["needs_chromium"] is False
    assert snap["issues"] == []
    assert snap["status"] == "ready"


def test_readiness_devtools_reports_browser_binary(tmp_path, monkeypatch) -> None:
    from weblens.browser import devtools
    from weblens.browser.readiness import collect_browser_readiness

    fake = tmp_path / "chrome.exe"
    fake.write_bytes(b"")
    monkeypatch.setattr(devtools, "find_browser", lambda *_a, **_k: fake)
    snap = collect_browser_readiness(
        _settings(browser_backend="devtools", browser_temp_dir=str(tmp_path)),
        playwright_available=False,
        chromium_ready=False,
    )
    engine = snap["engine"]
    assert engine["backend"] == "devtools"
    assert engine["needs_playwright"] is False
    assert engine["needs_chromium"] is False
    assert engine["browser_executable"] == str(fake)
    assert engine["browser_executable_found"] is True
    assert "playwright_not_installed" not in snap["issues"]
    assert "chromium_not_installed" not in snap["issues"]
    assert snap["status"] == "ready"


def test_readiness_devtools_reports_missing_browser(tmp_path, monkeypatch) -> None:
    from weblens.browser import devtools
    from weblens.browser.readiness import collect_browser_readiness

    monkeypatch.setattr(devtools, "find_browser", lambda *_a, **_k: None)
    snap = collect_browser_readiness(
        _settings(browser_backend="devtools", browser_temp_dir=str(tmp_path)),
        playwright_available=False,
        chromium_ready=False,
    )
    assert snap["issues"] == ["browser_executable_not_found"]
    assert snap["status"] == "degraded"
    assert snap["engine"]["browser_executable_found"] is False
    assert snap["engine"]["browser_executable"] is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9222",
        "http://localhost:9222",
        "ws://127.0.0.1:9222/devtools/browser/abc",
        "http://[::1]:9222",
    ],
)
def test_cdp_endpoint_accepts_loopback(url: str) -> None:
    assert cdp_endpoint_error(url) == ""
    assert validate_cdp_url(url) == url


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("", "required"),
        ("http://example.com:9222", "loopback"),
        ("http://10.0.0.5:9222", "loopback"),
        ("http://user:pass@127.0.0.1:9222", "credentials"),
        ("http://127.0.0.1", "port"),
        ("file:///tmp/x", "http(s)"),
    ],
)
def test_cdp_endpoint_rejects_unsafe_values(url: str, fragment: str) -> None:
    reason = cdp_endpoint_error(url)
    assert fragment in reason
    with pytest.raises(ValueError):
        validate_cdp_url(url)


# --- native fetch / observe -----------------------------------------------------


async def test_native_navigate_observe_extract() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text=HTML_PAGE)

    engine = _engine(handler)
    page = await engine.new_page(allowed_domains=["example.com"])
    assert isinstance(page, NativePage)
    assert page.url == "about:blank"
    await engine.navigate(page, "https://example.com/article")
    assert allowed_url(page) == "https://example.com/article"
    assert seen == ["https://example.com/article"]
    assert page.title == "Example article"

    obs = await engine.observe(page, max_chars=4000)
    assert obs.rendered is False
    assert obs.challenge is False
    assert "Main heading" in obs.text
    assert obs.elements

    result = await engine.extract(page, {"fields": [{"name": "heading", "selector": "h1"}]})
    assert result["records"][0]["heading"] == "Main heading"
    assert engine.capabilities()["javascript"] is False
    await engine.close()


def allowed_url(page: NativePage) -> str:
    return page.url


async def test_native_rejects_https_redirect_outside_allowlist() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.test/landing"})

    engine = _engine(handler)
    page = await engine.new_page(allowed_domains=["example.com"])
    with pytest.raises(BrowserDomainBlocked):
        await engine.navigate(page, "https://example.com/start")
    await engine.close()


async def test_native_blocks_destination_refused_by_policy() -> None:
    engine = _engine(lambda request: httpx.Response(200, text="ok"))
    page = await engine.new_page()
    with pytest.raises(BlockedURLError):
        await engine.navigate(page, "http://169.254.169.254/latest/meta-data")
    with pytest.raises(BlockedURLError):
        await engine.navigate(page, "file:///etc/passwd")
    await engine.close()


async def test_native_challenge_page_is_blocked_not_solved() -> None:
    wall = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><p>Checking your browser before accessing. Verify you are human.</p></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=wall)

    engine = _engine(handler)
    page = await engine.new_page(allowed_domains=["example.com"])
    await engine.navigate(page, "https://example.com/wall")
    obs = await engine.observe(page, max_chars=4000)
    assert obs.challenge is True
    assert obs.challenge_vendor == "cloudflare"
    await engine.close()


async def test_native_non_textual_content_is_flagged() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF-1.4")

    engine = _engine(handler)
    page = await engine.new_page(allowed_domains=["example.com"])
    await engine.navigate(page, "https://example.com/file.pdf")
    assert page.html == ""
    assert any("unsupported_content_type" in w for w in page.warnings)
    await engine.close()


async def test_native_adblock_blocks_and_records() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<p>ad</p>")

    engine = _engine(handler, browser_adblock_enabled=True, browser_adblock_extra_domains="ads.example.test")
    page = await engine.new_page()
    with pytest.raises(BrowserDomainBlocked):
        await engine.navigate(page, "https://ads.example.test/banner.js")
    metrics = engine.adblock_metrics()
    assert metrics["checked"] >= 1
    assert metrics["blocked"] >= 1
    await engine.close()


async def test_native_timeout_becomes_retryable_fetch_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    engine = _engine(handler)
    page = await engine.new_page(allowed_domains=["example.com"])
    with pytest.raises(FetchError) as excinfo:
        await engine.navigate(page, "https://example.com/slow")
    assert excinfo.value.retryable is True
    await engine.close()


async def test_native_refuses_interactive_actions_but_follows_links() -> None:
    pages = {
        "https://example.com/start": HTML_PAGE,
        "https://example.com/next": "<html><head><title>Next</title></head><body><p>Arrived.</p></body></html>",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=pages.get(str(request.url), "<html><body>missing</body></html>"),
        )

    engine = _engine(handler)
    page = await engine.new_page(allowed_domains=["example.com"])
    await engine.navigate(page, "https://example.com/start")
    obs = await engine.observe(page, max_chars=4000)
    click_ref = next(el["ref"] for el in obs.elements if "Next" in str(el.get("name", "")))
    await engine.act(page, ActionKind.CLICK, node=click_ref)
    assert page.url == "https://example.com/next"
    assert page.history == ["https://example.com/start"]

    for kind, kwargs in (
        (ActionKind.TYPE, {"node": "e1", "value": "hello"}),
        (ActionKind.SUBMIT, {"node": "e1"}),
        (ActionKind.EVALUATE, {"value": "document.cookie"}),
        (ActionKind.CHECK, {"node": "e1"}),
    ):
        with pytest.raises(BrowserActionRejected):
            await engine.act(page, kind, **kwargs)

    # Back/forward work from the in-memory history.
    await engine.act(page, ActionKind.BACK)
    assert page.url == "https://example.com/start"
    await engine.act(page, ActionKind.FORWARD)
    assert page.url == "https://example.com/next"
    await engine.close()


async def test_native_close_is_idempotent() -> None:
    engine = _engine(lambda request: httpx.Response(200, text="<p>x</p>"))
    await engine.close()
    await engine.close()
    assert engine._client is None


# --- runtime integration through FakeBrowserEngine -------------------------------


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def doc_runtime():
    from weblens.browser.engine import FakeBrowserEngine
    from weblens.browser.runtime import BrowserRuntime

    settings = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        cache_enabled=False,
        search_providers="ddg",
    )
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine, clock=Clock())
    return runtime, engine, settings


async def _open_doc(runtime, engine, html: str, url: str = "https://example.com/page"):
    created = await runtime.create_session("t", allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]
    async with runtime._lock:
        session = runtime._sessions[("t", sid)]
        session.page.url = url
        session.page.html = html
        session.page.text = "Example readable body text about testing."
        session.page.title = "Example article"
    return sid, lease


async def test_runtime_document_views(doc_runtime) -> None:
    runtime, engine, _settings = doc_runtime
    html = (
        HTML_PAGE.replace(
            "</body>",
            "<table><tr><th>Name</th><th>Price</th></tr><tr><td>Widget</td><td>9</td></tr></table>"
            "<form action='/buy' method='post'><label for='pw'>Password</label>"
            "<input id='pw' name='password' type='password'><select name='qty'><option>1</option></select>"
            "</form>"
            '<script type="application/ld+json">{"@type":"Product","name":"Widget"}</script>'
            "</body>",
        )
    )
    sid, lease = await _open_doc(runtime, engine, html)
    created_caps = (await runtime.list_sessions("t"))[0]
    assert created_caps["session_id"] == sid

    meta = await runtime.metadata("t", sid, lease)
    assert meta["title"] == "Example article"
    assert meta["description"] == "A short description"
    assert meta["canonical"] == "https://example.com/canonical"

    links = await runtime.links("t", sid, lease)
    assert links["links"][0]["href"] == "https://example.com/next"
    assert links["links"][0]["internal"] is True

    tables = await runtime.tables("t", sid, lease)
    assert tables["tables"][0]["headers"] == ["Name", "Price"]
    assert tables["tables"][0]["rows"] == [["Widget", "9"]]

    forms = await runtime.forms("t", sid, lease)
    password = next(f for f in forms["forms"][0]["fields"] if f["name"] == "password")
    assert password["secret"] is True
    assert "value" not in password

    tree = await runtime.tree("t", sid, lease)
    assert tree["headings"][0] == {"level": 1, "text": "Main heading"}

    data = await runtime.structured_data("t", sid, lease)
    assert data["items"] == [{"@type": "Product", "name": "Widget"}]

    source = await runtime.html("t", sid, lease, max_chars=500)
    assert source["truncated"] is True
    assert "Example article" in source["html"]

    cookies = await runtime.cookies("t", sid, lease)
    assert cookies["count"] == 0
    assert cookies["values_redacted"] is True


async def test_runtime_document_views_block_on_challenge(doc_runtime) -> None:
    runtime, engine, _settings = doc_runtime
    sid, lease = await _open_doc(
        runtime, engine, "<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>"
    )
    async with runtime._lock:
        runtime._sessions[("t", sid)].page.challenge = True
    result = await runtime.html("t", sid, lease)
    assert result["status"] == "blocked"
    assert result["html"] == ""
    links = await runtime.links("t", sid, lease)
    assert links["status"] == "blocked"
    assert links["links"] == []


async def test_read_views_ignore_injected_cosmetic_styles(doc_runtime) -> None:
    """WebLens' adblock stylesheet is injection, not page content.

    The Chromium and DevTools engines add a multi-hundred-kilobyte
    ``<style id="weblens-adblock-style">`` to every document. If it stayed in
    the HTML the read views parse, it would crowd the real document out of
    their input bound and links, tables, forms and headings would come back
    empty on every normally-filtered page.
    """
    runtime, engine, _settings = doc_runtime
    injected = '<style id="weblens-adblock-style">' + (".ad{\n" * 100) + "}</style>"
    site = "<style id='weblens-adblock-site-style'>.promo{display:none}</style>"
    own = "<style>.lead{color:#333}</style>"
    page = (
        f"<html><head><title>Filtered page</title>{own}{injected}{site}</head><body>"
        "<h1>Field report</h1>"
        "<a href='/next'>Next page</a>"
        "<table><tr><th>Model</th></tr><tr><td>Atlas-7</td></tr></table>"
        "</body></html>"
    )
    sid, lease = await _open_doc(runtime, engine, page)

    tables = await runtime.tables("t", sid, lease)
    assert tables["count"] == 1
    assert tables["tables"][0]["rows"] == [["Atlas-7"]]
    links = await runtime.links("t", sid, lease)
    assert [link["href"] for link in links["links"]] == ["https://example.com/next"]
    tree = await runtime.tree("t", sid, lease)
    assert tree["headings"][0] == {"level": 1, "text": "Field report"}
    source = await runtime.html("t", sid, lease)
    assert "weblens-adblock" not in source["html"]
    assert own in source["html"]


async def test_runtime_screenshot_and_pdf_unsupported_on_fake(doc_runtime) -> None:
    runtime, engine, _settings = doc_runtime
    sid, lease = await _open_doc(runtime, engine, HTML_PAGE)
    assert await runtime.screenshot("t", sid, lease) is None
    assert await runtime.pdf("t", sid, lease) is None


async def test_evaluate_disabled_by_default(doc_runtime) -> None:
    runtime, engine, _settings = doc_runtime
    sid, lease = await _open_doc(runtime, engine, HTML_PAGE)
    with pytest.raises(BrowserActionRejected) as excinfo:
        await runtime.act("t", sid, lease, "evaluate", value="1+1")
    assert "disabled" in str(excinfo.value)


async def test_evaluate_requires_approval_and_returns_bounded_result(doc_runtime) -> None:
    runtime, engine, settings = doc_runtime
    settings.browser_evaluate_enabled = True
    sid, lease = await _open_doc(runtime, engine, HTML_PAGE)
    waiting = await runtime.act("t", sid, lease, "evaluate", value="1+1", allow_mutation=True)
    assert waiting["status"] == "waiting_approval"
    prepared = waiting["prepared"]
    assert prepared["requires_approval"] is True
    assert prepared["approval_id"]

    result = await runtime.execute_action(
        "t", sid, lease, approval_id=prepared["approval_id"], action_hash=prepared["action_hash"]
    )
    assert result.kind == "evaluate"
    assert result.eval_result == {"expression": "1+1", "value": None}
    assert result.to_dict()["eval_result"] == {"expression": "1+1", "value": None}

    # The approval is one-use.
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            "t", sid, lease, approval_id=prepared["approval_id"], action_hash=prepared["action_hash"]
        )


async def test_session_reports_engine_and_capabilities(doc_runtime) -> None:
    runtime, _engine, _settings = doc_runtime
    created = await runtime.create_session("t")
    assert created["engine"] == "fake"
    assert created["capabilities"]["name"] == "fake"
    assert created["capabilities"]["evaluate"] is True


def test_native_capabilities_shape() -> None:
    caps = NativeEngine(_settings()).capabilities()
    assert caps["name"] == "weblens-native"
    assert caps["engine"] == "native"
    assert caps["screenshot"] is False
    assert json.dumps(caps)  # JSON-serialisable for create_session / doctor


async def test_observe_cache_returns_independent_observations() -> None:
    engine = NativeEngine(_settings())
    page = NativePage(
        url="https://example.com/page",
        html=HTML_PAGE,
        generation=1,
        document_id="doc-1",
        allowed_domains=["example.com"],
    )
    first = await engine.observe(page, max_chars=2000)
    second = await engine.observe(page, max_chars=2000)
    assert first is not second
    assert first.text == second.text
    assert first.dom_hash == second.dom_hash
    assert first.elements == second.elements

    # The runtime annotates observations in place; mutating one must not leak
    # into the cached copy used by the next view.
    first.warnings.append("mutated")
    first.injection.append("mutated")
    if first.elements:
        first.elements[0]["name"] = "mutated"
    third = await engine.observe(page, max_chars=2000)
    assert "mutated" not in third.warnings
    assert "mutated" not in third.injection
    assert third.elements == second.elements

    # A different text budget is a different observation.
    long_page = NativePage(
        url="https://example.com/long",
        html=HTML_PAGE.replace(
            "<p>Some readable body text about examples.</p>",
            "<p>" + "Long paragraph words. " * 60 + "</p>",
        ),
        generation=1,
        document_id="doc-long",
        allowed_domains=["example.com"],
    )
    big = await engine.observe(long_page, max_chars=2000)
    short = await engine.observe(long_page, max_chars=200)
    assert len(short.text) <= 200
    assert short.text != big.text
    assert short is not big


async def test_observe_cache_invalidates_when_document_changes() -> None:
    engine = NativeEngine(_settings())
    page = NativePage(
        url="https://example.com/page",
        html=HTML_PAGE,
        generation=1,
        document_id="doc-1",
        allowed_domains=["example.com"],
    )
    before = await engine.observe(page, max_chars=2000)

    # A real navigation bumps generation and swaps the HTML.
    page.html = HTML_PAGE.replace("Main heading", "Second heading")
    page.generation = 2
    page.document_id = "doc-2"
    after = await engine.observe(page, max_chars=2000)
    assert after.dom_hash != before.dom_hash
    assert after.generation == 2
    assert after.document_id == "doc-2"
    assert "Second heading" in after.text

    # Even a direct HTML swap without a generation bump is detected by digest.
    page.html = HTML_PAGE.replace("Next page", "Other link")
    direct = await engine.observe(page, max_chars=2000)
    assert direct.dom_hash != after.dom_hash
    assert any(item.get("name") == "Other link" for item in direct.elements)
