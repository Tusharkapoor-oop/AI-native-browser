"""Parity tests for the lightweight document probe and snapshot fast paths.

The read-only scrape views (markdown, links, tables, metadata, ...) and
extraction inspect the document through ``observe_document`` instead of the
full ``observe`` so they skip the readability text and element snapshot they
never consume. These tests pin that the fast path returns the same URL, title,
challenge verdict, vendor and document identity as the exact full path - and
that it still falls back to the full detector for obfuscated markers.
"""

from __future__ import annotations

from typing import Any

import pytest
from lxml import html as lxml_html

from weblens.agent_browser import snapshot as snapshot_module
from weblens.browser import engine as engine_module
from weblens.browser.devtools_engine import DevToolsEngine, DevToolsPage
from weblens.browser.engine import FakeBrowserEngine, PageObservation
from weblens.browser.native import NativeEngine, NativePage
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings

TENANT = "test-tenant"
BASE = "https://example.com/post"


def _settings(**extra: Any) -> Settings:
    defaults: dict[str, Any] = {
        "allow_browser": True,
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_backend": "native",
        "cache_enabled": False,
        "search_providers": "ddg",
        "browser_timeout_s": 5.0,
        "browser_adblock_enabled": False,
        "browser_settle_timeout_s": 0.0,
    }
    defaults.update(extra)
    return Settings(**defaults)


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


_PLAIN_HTML = """<!doctype html>
<html><head><title>Plain article</title></head>
<body><main><article><h1>Plain article</h1>
<p>Some readable body text about examples that is long enough for a reader.</p>
</article></main></body></html>"""

# Every case must be a challenge page under the exact detector. Some markers
# only appear after entity decoding or tag stripping, which is what the cheap
# prefilter's text-stream superset exists to catch.
_CHALLENGE_CASES = {
    "html-marker": '<html><body><div id="cf-challenge-running">Please wait</div></body></html>',
    "title-marker": "<html><head><title>Just a moment...</title></head><body><p>Wait.</p></body></html>",
    "localized-short": (
        "<html><head><title>Verificação</title></head><body><p>Verifique se você é humano</p></body></html>"
    ),
    "split-tag": (
        "<html><head><title>Wait</title></head><body><article><p>"
        "Please veri<span>fy</span> you are human to continue.</p></article></body></html>"
    ),
    "entity": (
        "<html><head><title>Wait</title></head><body><article><p>"
        "Please ver&#105;fy you are human.</p></article></body></html>"
    ),
    "long-article-title-marker": (
        "<html><head><title>Attention Required! | Cloudflare</title></head><body><p>"
        + "lorem ipsum dolor sit amet " * 60
        + "</p></body></html>"
    ),
}


def _same_document_identity(full: PageObservation, probe: PageObservation) -> None:
    assert probe.url == full.url
    assert probe.title == full.title
    assert probe.challenge == full.challenge
    assert probe.challenge_vendor == full.challenge_vendor
    assert probe.document_id == full.document_id
    assert probe.generation == full.generation
    assert probe.dom_hash == full.dom_hash


@pytest.mark.parametrize("name", sorted(_CHALLENGE_CASES))
async def test_native_probe_matches_full_observe_on_challenge_pages(name: str) -> None:
    html = _CHALLENGE_CASES[name]
    engine = NativeEngine(_settings())
    page = NativePage(url=BASE, html=html, generation=1, document_id="doc-1")
    full = await engine.observe(page, max_chars=8000)
    probe = await engine.observe_document(page, max_chars=8000)
    if name != "split-tag":
        # The split-tag page is a parity case only: the reader separates the
        # inline span so the exact detector does not fire, while the probe's
        # text-stream prefilter still sends it through the exact detector.
        assert full.challenge is True, name
    _same_document_identity(full, probe)


async def test_native_probe_skips_snapshot_on_ordinary_page(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = NativeEngine(_settings())

    def boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("build_snapshot must not run for an ordinary document probe")

    monkeypatch.setattr(snapshot_module, "build_snapshot", boom)
    page = NativePage(url=BASE, html=_PLAIN_HTML, generation=1, document_id="doc-1")
    probe = await engine.observe_document(page, max_chars=8000)
    assert probe.challenge is False
    assert probe.challenge_vendor == ""
    assert probe.title == "Plain article"
    assert probe.url == BASE
    assert probe.text == ""
    assert probe.elements == []


async def test_native_probe_uses_full_detector_when_marker_present(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = snapshot_module.build_snapshot

    def spy(html_text: str, *args: object, **kwargs: object) -> object:
        calls.append(html_text)
        return real(html_text, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(snapshot_module, "build_snapshot", spy)
    engine = NativeEngine(_settings())
    page = NativePage(url=BASE, html=_CHALLENGE_CASES["title-marker"], generation=1, document_id="doc-1")
    probe = await engine.observe_document(page, max_chars=8000)
    assert probe.challenge is True
    assert calls, "a challenge candidate must be re-checked by the exact full detector"


async def test_native_plain_probe_parity_with_full_observe() -> None:
    engine = NativeEngine(_settings())
    page = NativePage(url=BASE, html=_PLAIN_HTML, generation=1, document_id="doc-1")
    full = await engine.observe(page, max_chars=8000)
    probe = await engine.observe_document(page, max_chars=8000)
    assert full.challenge is False
    _same_document_identity(full, probe)


async def test_devtools_probe_matches_full_observe_without_transport() -> None:
    engine = DevToolsEngine(_settings())
    page = DevToolsPage(
        target_id="target-1",
        context_id="ctx-1",
        session_id="sess-1",
        allowed=["example.com"],
        url=BASE,
        accounted_url=BASE,
        generation=1,
        document_id="doc-1",
        html=_PLAIN_HTML,
    )
    full = await engine.observe(page, max_chars=8000)
    probe = await engine.observe_document(page, max_chars=8000)
    assert full.challenge is False
    _same_document_identity(full, probe)
    assert probe.text == ""
    assert probe.elements == []

    challenge_page = DevToolsPage(
        target_id="target-2",
        context_id="ctx-1",
        session_id="sess-1",
        allowed=["example.com"],
        url=BASE,
        accounted_url=BASE,
        generation=1,
        document_id="doc-1",
        html=_CHALLENGE_CASES["html-marker"],
    )
    blocked = await engine.observe_document(challenge_page, max_chars=8000)
    assert blocked.challenge is True
    assert blocked.challenge_vendor


def test_may_be_challenge_is_a_superset_of_exact_detection() -> None:
    for name, html in {**_CHALLENGE_CASES, "plain": _PLAIN_HTML}.items():
        title = snapshot_module.document_title(html)
        probe_flag = engine_module._may_be_challenge(html, BASE, title)
        exact = engine_module.detect_challenge("", BASE, title) or engine_module._detect_challenge_in_html(html)
        if exact:
            assert probe_flag is True, name  # prefilter must never miss a real match
    assert engine_module._may_be_challenge(_PLAIN_HTML, BASE, "Plain article") is False
    assert engine_module._may_be_challenge("", BASE, "") is False
    # A tag-split marker is caught by the prefilter's text stream even when the
    # reader separates the inline nodes; the probe then defers to full observe.
    assert engine_module._may_be_challenge(_CHALLENGE_CASES["split-tag"], BASE, "Wait") is True


def test_document_title_matches_snapshot_title() -> None:
    samples = [
        _PLAIN_HTML,
        "<html><head><title>A &amp; B</title></head><body><p>x</p></body></html>",
        "<html><head><title>  spaced \n title </title></head><body>x</body></html>",
        "<html><body><p>no title</p></body></html>",
        "<p>fragment only</p>",
        "   ",
    ]
    for html in samples:
        snap = snapshot_module.build_snapshot(html, BASE)
        assert snapshot_module.document_title(html) == snap.title


def test_cached_selector_matches_uncached_for_every_anchor() -> None:
    html = (
        "<html><body><div id='main'><p><a href='/1'>one</a><a href='/2'>two</a></p>"
        "<ul><li><a href='/3'>three</a></li><li><a href='/4'>four</a></li></ul></div>"
        "<footer><a href='/5'>five</a></footer></body></html>"
    )
    root = lxml_html.fromstring(html)
    anchors = list(root.xpath("//a"))
    assert len(anchors) == 5
    cache: dict[object, object] = {}
    for anchor in anchors:
        assert snapshot_module._selector_for(anchor, cache) == snapshot_module._selector_for(anchor)

    detached = lxml_html.fragment_fromstring("<a href='/x'>Root</a>")
    parent = detached.getparent()
    if parent is not None:
        parent.remove(detached)
    assert snapshot_module._selector_for(detached, {}) == "a"


def test_snapshot_candidate_tag_prefilter_keeps_every_actionable_element() -> None:
    html = """<html><body>
    <h1>Heading not addressable</h1>
    <span role="button">Go</span>
    <span>Plain text span</span>
    <button>Submit order</button>
    <a href="/next">Next</a>
    <form><input name="q" placeholder="Search"></form>
    </body></html>"""
    snap = snapshot_module.build_snapshot(html, BASE)
    roles = [element.role for element in snap.elements]
    assert roles == ["button", "button", "link", "form", "textbox"]
    names = [element.name for element in snap.elements]
    assert "Go" in names and "Submit order" in names and "Next" in names
    assert snap.headings == ["Heading not addressable"]


class _ProbeSpy(FakeBrowserEngine):
    """Fake adapter recording which observation entry point the runtime used."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.probe_calls = 0
        self.observe_calls = 0

    async def observe(self, page: Any, *, max_chars: int = 8000) -> PageObservation:
        self.observe_calls += 1
        return await super().observe(page, max_chars=max_chars)

    async def observe_document(self, page: Any, *, max_chars: int = 8000) -> PageObservation:
        self.probe_calls += 1
        text = str(getattr(page, "text", "") or "")[:max_chars]
        page.challenge = bool(page.challenge) or engine_module.detect_challenge(
            text, str(getattr(page, "url", "")), str(getattr(page, "title", ""))
        )
        vendor = (
            engine_module._vendor_from_haystack(f"{page.url}\n{page.title}\n{text}".lower()) if page.challenge else ""
        )
        return PageObservation(
            url=str(page.url),
            title=str(page.title),
            text="",
            elements=[],
            document_id=str(page.document_id),
            generation=int(page.generation),
            dom_hash=str(page.dom_hash),
            challenge=bool(page.challenge),
            challenge_vendor=vendor,
        )


async def _session_obj(runtime: BrowserRuntime, session_id: str):
    async with runtime._lock:
        return runtime._sessions.get((TENANT, session_id))


async def test_runtime_views_and_extract_use_document_probe() -> None:
    settings = _settings(browser_max_text_chars=500, browser_max_steps=20, browser_action_ttl_s=60)
    adapter = _ProbeSpy(settings)
    runtime = BrowserRuntime(settings, adapter=adapter, clock=Clock())
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    assert session is not None
    session.page.url = BASE
    session.page.title = "Catalog"
    session.page.html = (
        "<html><head><title>Catalog</title></head><body><div class='catalog'><ul>"
        "<li class='item'><a href='/x'>Widget</a></li></ul></div>"
        "<article><p>Long enough prose for the markdown reader to keep this block.</p></article>"
        "</body></html>"
    )

    links = await runtime.links(TENANT, sid, lease)
    assert links["status"] == "ok"
    md = await runtime.markdown(TENANT, sid, lease)
    assert md["status"] == "ok"
    schema = {
        "container": "div.catalog",
        "items": {"selector": "li.item", "all": True, "fields": {"name": "a"}},
    }
    extracted = await runtime.extract(TENANT, sid, lease, schema)
    assert extracted["status"] == "ok"
    assert extracted["records"][0]["items"][0]["name"] == "Widget"

    assert adapter.probe_calls == 3
    assert adapter.observe_calls == 0


async def test_runtime_probe_still_blocks_challenge_pages() -> None:
    settings = _settings(browser_max_text_chars=500)
    adapter = _ProbeSpy(settings)
    runtime = BrowserRuntime(settings, adapter=adapter, clock=Clock())
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    assert session is not None
    session.page.url = BASE
    session.page.title = "Just a moment..."
    session.page.html = _CHALLENGE_CASES["title-marker"]
    session.page.text = "Just a moment... checking your browser"

    blocked = await runtime.links(TENANT, sid, lease)
    assert blocked["status"] == "blocked"
    assert blocked["challenge_vendor"]
    result = await runtime.extract(TENANT, sid, lease, {"container": "article", "fields": {"title": "h1"}})
    assert result["status"] == "blocked"
    assert result["records"] == []
    assert adapter.probe_calls == 2
    assert adapter.observe_calls == 0
