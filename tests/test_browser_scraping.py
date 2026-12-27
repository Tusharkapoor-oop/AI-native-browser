"""Tests for the scraping-oriented browser views.

Covers the deterministic Markdown renderer, CSV table export, richer metadata
(icons, feeds, dates, JSON-LD, microdata), selector-scoped link/HTML views,
and the Blood-style nested/mapping extraction schema. No browser is launched.
"""

from __future__ import annotations

import pytest
from lxml import html as lxml_html

from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.extract import ExtractionSchemaError, extract_from_html, parse_schema
from weblens.browser.markdown import MarkdownError, html_to_markdown, node_to_markdown
from weblens.browser.pagemeta import (
    extract_links,
    extract_metadata,
    extract_tables,
    select_html,
    tables_to_csv,
)
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserActionRejected

TENANT = "test-tenant"
BASE = "https://example.com/post"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def runtime() -> BrowserRuntime:
    settings = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        browser_max_sessions_per_tenant=10,
        browser_session_idle_s=30,
        browser_max_steps=20,
        browser_max_typed_bytes=200,
        browser_max_text_chars=500,
        browser_action_ttl_s=60,
    )
    return BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())


async def _session_obj(runtime: BrowserRuntime, session_id: str):
    async with runtime._lock:
        return runtime._sessions.get((TENANT, session_id))


SAMPLE_HTML = """<!doctype html>
<html><body>
<nav><a href="/home">Home</a></nav>
<article class="post-content">
  <h1>Title &amp; More</h1>
  <p>Hello <strong>bold</strong> and <em>italic</em>, read the <a href="/docs/page">docs</a> or
  <a href="javascript:alert(1)">bad</a>. This paragraph is deliberately long enough that the
  main-content heuristic sees a real prose block with several sentences. It keeps going so that
  the article clearly outweighs the short navigation links at the top of the document.</p>
  <p hidden>hidden-attribute-secret</p>
  <p style="display: none">display-none-secret</p>
  <div aria-hidden="true">aria-hidden-secret</div>
  <ul><li>One</li><li>Two<ul><li>Nested</li></ul></li></ul>
  <ol start="3"><li>Third</li></ol>
  <pre><code class="language-python">print("hi")</code></pre>
  <blockquote><p>Quote</p></blockquote>
  <table><tr><th>Name</th><th>Price</th></tr><tr><td>A | B</td><td>2</td></tr></table>
  <img src="/img/pic.png" alt="Pic">
  <p><code>x=1</code> and <del>old</del></p>
  <hr>
  <script>alert(1)</script>
  <iframe src="https://evil.example/embed"></iframe>
</article>
</body></html>"""


# --- markdown renderer ---------------------------------------------------------


def test_markdown_renders_core_constructs() -> None:
    result = html_to_markdown(SAMPLE_HTML, BASE)
    md = result["markdown"]
    assert result["chars"] == len(md)
    assert result["truncated"] is False
    assert "# Title & More" in md
    assert "**bold**" in md
    assert "*italic*" in md
    assert "[docs](https://example.com/docs/page)" in md
    assert "javascript:" not in md
    assert "bad" in md
    assert "hidden-attribute-secret" not in md
    assert "display-none-secret" not in md
    assert "aria-hidden-secret" not in md
    assert "- One" in md
    assert "  - Nested" in md
    assert "3. Third" in md
    assert '```python\nprint("hi")\n```' in md
    assert "> Quote" in md
    assert "| Name | Price |" in md
    assert "A \\| B" in md
    assert "![Pic](https://example.com/img/pic.png)" in md
    assert "`x=1`" in md
    assert "~~old~~" in md
    assert "alert(1)" not in md
    assert "evil.example" not in md


def test_markdown_toggles_links_and_images() -> None:
    no_links = html_to_markdown(SAMPLE_HTML, BASE, links=False)["markdown"]
    assert "docs" in no_links
    assert "](https://example.com/docs/page)" not in no_links
    assert "![Pic]" in no_links

    no_images = html_to_markdown(SAMPLE_HTML, BASE, images=False)["markdown"]
    assert "![Pic]" not in no_images
    assert "image" not in no_images.split("# Title & More", 1)[1][:40]


def test_markdown_selector_scopes_and_reports_missing() -> None:
    scoped = html_to_markdown(SAMPLE_HTML, BASE, selector="nav")
    assert scoped["markdown"] == "[Home](https://example.com/home)"
    assert scoped["selector"] == "nav"

    missing = html_to_markdown(SAMPLE_HTML, BASE, selector=".does-not-exist")
    assert missing["markdown"] == ""
    assert missing["chars"] == 0
    assert "selector_not_found" in missing["warnings"]


def test_markdown_main_only_prefers_article() -> None:
    scoped = html_to_markdown(SAMPLE_HTML, BASE, main_only=True)
    assert scoped["main_only"] is True
    assert "# Title & More" in scoped["markdown"]
    assert "[Home]" not in scoped["markdown"]


def test_markdown_truncates_with_warning() -> None:
    paragraphs = "".join(f"<p>Paragraph number {i} with enough words to grow.</p>" for i in range(40))
    long_html = f"<html><body>{paragraphs}</body></html>"
    result = html_to_markdown(long_html, BASE, max_chars=120)
    assert result["truncated"] is True
    assert result["chars"] <= 120
    assert result["total_chars"] > 120
    assert "truncated" in result["warnings"]


def test_markdown_handles_empty_and_rejects_bad_options() -> None:
    empty = html_to_markdown("   ", BASE)
    assert empty["markdown"] == ""
    assert "empty_document" in empty["warnings"]

    with pytest.raises(MarkdownError):
        html_to_markdown("<p>x</p>", BASE, selector="div[")
    with pytest.raises(MarkdownError):
        html_to_markdown("<p>x</p>", BASE, max_chars=50)
    with pytest.raises(MarkdownError):
        html_to_markdown("<p>x</p>", BASE, selector="   ")


def test_node_to_markdown_renders_fragments() -> None:
    node = lxml_html.fromstring('<p>Hello <b>world</b> and <a href="/x">link</a></p>')
    assert node_to_markdown(node, BASE) == "Hello **world** and [link](https://example.com/x)"
    inline = lxml_html.fromstring("<a href='/y'>only</a>")
    assert node_to_markdown(inline, BASE) == "[only](https://example.com/y)"


# --- tables --------------------------------------------------------------------


TABLE_HTML = """<html><body>
<table role="presentation"><tr><td>layout cell</td></tr></table>
<div class="data">
<table><caption>Pricing</caption>
<tr><th>Item</th><th colspan="2">Price</th></tr>
<tr><td rowspan="2">Widget</td><td>USD</td><td>9.99</td></tr>
<tr><td>EUR</td><td>8.50</td></tr>
</table>
</div>
<table><tr><td>Outside</td></tr></table>
</body></html>"""


def test_tables_expand_spans_skip_layout_and_scope() -> None:
    result = extract_tables(TABLE_HTML)
    assert result["count"] == 2
    first = result["tables"][0]
    assert first["caption"] == "Pricing"
    assert first["headers"] == ["Item", "Price", ""]
    assert first["rows"] == [["Widget", "USD", "9.99"], ["Widget", "EUR", "8.50"]]
    assert first["row_count"] == 2
    for table in result["tables"]:
        flat = " ".join(" ".join(row) for row in table["rows"])
        assert "layout cell" not in flat

    scoped = extract_tables(TABLE_HTML, selector="div.data")
    assert scoped["count"] == 1
    assert scoped["tables"][0]["caption"] == "Pricing"


def test_tables_to_csv_quotes_and_bounds() -> None:
    csv_text, truncated = tables_to_csv(
        [
            {"headers": ["a", "b"], "rows": [['x,"y"', "z"], ["line\nbreak", "2"]]},
            {"headers": [], "rows": [["second", "table"]]},
        ]
    )
    assert truncated is False
    assert csv_text == 'a,b\r\n"x,""y""",z\r\n"line\nbreak",2\r\n\r\nsecond,table\r\n'

    rows = [[str(i), "x" * 20] for i in range(20)]
    short, cut = tables_to_csv([{"headers": ["n", "v"], "rows": rows}], max_chars=100)
    assert cut is True
    assert len(short) <= 100
    assert short.endswith("\r\n")


# --- metadata / links / html selector ------------------------------------------


META_HTML = """<html lang="en"><head>
<title>My Post</title>
<meta name="description" content="Desc">
<meta name="author" content="Ada">
<meta property="article:published_time" content="2026-01-02T03:04:05Z">
<meta property="article:modified_time" content="2026-02-03T04:05:06Z">
<link rel="canonical" href="/post">
<link rel="icon" href="/favicon.ico" sizes="16x16" type="image/x-icon">
<link rel="apple-touch-icon" href="/apple.png" sizes="180x180">
<link rel="alternate" type="application/rss+xml" title="Feed" href="/feed.xml">
<link rel="alternate" hreflang="fr" href="/fr/post">
<meta property="og:title" content="OG Title">
</head><body>
<div itemscope itemtype="https://schema.org/Article">
  <span itemprop="headline">Headline</span>
  <span itemprop="author" itemscope itemtype="https://schema.org/Person"><span itemprop="name">Grace</span></span>
  <a itemprop="url" href="/post">link</a>
</div>
<script type="application/ld+json">{"@type":"BlogPosting","headline":"LD Head"}</script>
</body></html>"""


def test_metadata_reports_icons_feeds_dates_jsonld_and_microdata() -> None:
    meta = extract_metadata(META_HTML, BASE)
    assert meta["title"] == "My Post"
    assert meta["canonical"] == "https://example.com/post"
    assert meta["favicon"] == "https://example.com/favicon.ico"
    assert [icon["href"] for icon in meta["icons"]] == [
        "https://example.com/favicon.ico",
        "https://example.com/apple.png",
    ]
    assert meta["feeds"] == [
        {"href": "https://example.com/feed.xml", "type": "application/rss+xml", "title": "Feed"}
    ]
    assert any(item["hreflang"] == "fr" for item in meta["alternates"])
    assert meta["author"] == "Ada"
    assert meta["published"] == "2026-01-02T03:04:05Z"
    assert meta["modified"] == "2026-02-03T04:05:06Z"
    assert meta["og"].get("title") == "OG Title"
    assert meta["json_ld"] and meta["json_ld"][0]["headline"] == "LD Head"
    assert meta["microdata"], "microdata should be extracted"
    article = meta["microdata"][0]
    assert "https://schema.org/Article" in article["type"]
    assert article["properties"]["headline"] == ["Headline"]
    assert article["properties"]["url"] == ["/post"]
    author = article["properties"]["author"]
    assert isinstance(author[0], dict)
    assert author[0]["properties"]["name"] == ["Grace"]


def test_metadata_microdata_dates_used_when_meta_absent() -> None:
    html = (
        "<html><body><article itemscope itemtype='https://schema.org/NewsArticle'>"
        "<time itemprop='datePublished' datetime='2026-05-06'>May 6</time>"
        "<time itemprop='dateModified' datetime='2026-05-07'>May 7</time>"
        "</article></body></html>"
    )
    meta = extract_metadata(html, BASE)
    assert meta["published"] == "2026-05-06"
    assert meta["modified"] == "2026-05-07"
    assert meta["author"] == ""


def test_links_selector_scoping_and_dedupe() -> None:
    html = (
        "<html><body><nav><a href='/a'>A</a><a href='/a'>A again</a>"
        "<a href='https://other.example/b'>B</a><a href='javascript:void(0)'>skip</a></nav>"
        "<main><a href='/c'>C</a></main></body></html>"
    )
    scoped = extract_links(html, BASE, selector="nav")
    assert [link["href"] for link in scoped["links"]] == [
        "https://example.com/a",
        "https://other.example/b",
    ]
    assert scoped["links"][0]["internal"] is True
    assert scoped["links"][1]["internal"] is False
    assert scoped["selector"] == "nav"


def test_select_html_scopes_and_bounds() -> None:
    scoped = select_html("<html><body><div id='x'><p>Hello</p></div><p>Other</p></body></html>", "#x")
    assert scoped["html"] == '<div id="x"><p>Hello</p></div>'
    assert scoped["truncated"] is False

    missing = select_html("<html><body><p>Hello</p></body></html>", "#missing")
    assert missing["html"] == ""
    assert "selector_not_found" in missing["warnings"]

    with pytest.raises(ValueError):
        select_html("<p>x</p>", "div[")
    with pytest.raises(ValueError):
        select_html("<p>x</p>", "#x", max_chars=10)


# --- nested / mapping extraction schema ----------------------------------------


NESTED_HTML = """<html><body>
<div class="catalog">
  <h1>Shop</h1>
  <ul>
    <li class="item"><a href="/p/1">Widget</a><b class="price">$1,299.50</b></li>
    <li class="item"><a href="/p/2">Gadget</a><b class="price">$20</b></li>
  </ul>
</div>
</body></html>"""


def test_extract_mapping_schema_with_nested_records() -> None:
    schema = {
        "container": "div.catalog",
        "title": "h1",
        "items": {
            "selector": "li.item",
            "all": True,
            "fields": {
                "name": {"selector": "a"},
                "href": {"selector": "a", "attr": "href", "absolute": True},
                "price": {"selector": ".price", "type": "number"},
            },
        },
    }
    result = extract_from_html(NESTED_HTML, schema, base_url=BASE)
    assert result["status"] == "ok"
    record = result["records"][0]
    assert record["title"] == "Shop"
    assert record["items"] == [
        {"name": "Widget", "href": "https://example.com/p/1", "price": 1299.5},
        {"name": "Gadget", "href": "https://example.com/p/2", "price": 20},
    ]


def test_extract_single_nested_record_and_list_alias() -> None:
    schema = {
        "fields": [
            {"name": "title", "selector": "h1"},
            {
                "name": "first_item",
                "selector": "li.item",
                "fields": {"name": "a", "price": {"selector": ".price", "type": "number"}},
            },
            {"name": "names", "selector": "li.item a", "all": True, "list": True},
        ]
    }
    record = extract_from_html(NESTED_HTML, schema, base_url=BASE)["records"][0]
    assert record["first_item"] == {"name": "Widget", "price": 1299.5}
    assert record["names"] == ["Widget", "Gadget"]

    # mapping form at the top level, no container => body
    mapped = extract_from_html(NESTED_HTML, {"headline": "h1", "names": {"selector": "li.item a", "all": True}})
    assert mapped["records"][0] == {"headline": "Shop", "names": ["Widget", "Gadget"]}


def test_extract_regex_replace_string_and_markdown_type() -> None:
    html = (
        "<html><body><article class='post'>"
        "<p class='sku'>SKU: AB-1234 and CD-5678</p>"
        "<p class='amount'>USD 19.50</p>"
        "<a class='ref' href='/next'>Next</a>"
        "<div class='body'><h2>Head</h2><p>See <a href='rel'>rel</a> and <b>bold</b>.</p></div>"
        "</article></body></html>"
    )
    schema = {
        "fields": [
            {"name": "code", "selector": ".sku", "regex": r"SKU:\s*([A-Z]{2}-\d+)", "replace": "[$1]"},
            {"name": "amount", "selector": ".amount", "regex": "[^0-9.]+", "replace": "", "type": "number"},
            {"name": "md", "selector": ".body", "type": "markdown"},
            {"name": "link", "selector": ".ref", "attr": "href"},
        ]
    }
    record = extract_from_html(html, schema, base_url=BASE)["records"][0]
    # Blood semantics: with replace, every match is substituted and the rest stays.
    assert record["code"] == "[AB-1234] and CD-5678"
    assert record["amount"] == 19.5
    assert record["md"].startswith("## Head")
    assert "[rel](https://example.com/rel)" in record["md"]
    assert "**bold**" in record["md"]
    assert record["link"] == "/next"


@pytest.mark.parametrize(
    "schema",
    [
        {"fields": {}},
        {"fields": {"": "h1"}},
        {"fields": {"a": 3}},
        {"fields": {"a": {"fields": "h1"}}},
        {"fields": [{"name": "a", "fields": []}]},
        {"fields": [{"name": "a", "fields": {"b": "p"}, "type": "text"}]},
        {"fields": [{"name": "a", "fields": {"b": "p"}, "attr": "href"}]},
        {"fields": [{"name": "a", "fields": [{"name": "x"}, {"name": "x"}]}]},
        {"fields": [{"name": "a", "replace": "[$1]"}]},
        {"fields": [{"name": "a", "all": "yes"}]},
        {"fields": []},
    ],
)
def test_extract_nested_schema_fails_closed(schema) -> None:
    with pytest.raises(ExtractionSchemaError):
        parse_schema(schema)


# --- runtime integration -------------------------------------------------------


async def test_runtime_markdown_view(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = BASE
    session.page.html = SAMPLE_HTML

    result = await runtime.markdown(TENANT, sid, lease)
    assert result["status"] == "ok"
    assert "# Title & More" in result["markdown"]
    assert result["truncated"] is False
    assert result["source_chars"] == len(SAMPLE_HTML)

    scoped = await runtime.markdown(TENANT, sid, lease, selector="nav")
    assert scoped["markdown"] == "[Home](https://example.com/home)"

    plain = await runtime.markdown(TENANT, sid, lease, links=False, images=False)
    assert "](https://example.com/docs/page)" not in plain["markdown"]
    assert "![Pic]" not in plain["markdown"]

    with pytest.raises(BrowserActionRejected):
        await runtime.markdown(TENANT, sid, lease, max_chars=50)
    with pytest.raises(BrowserActionRejected):
        await runtime.markdown(TENANT, sid, lease, selector="div[")


async def test_runtime_markdown_blocked_on_challenge(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "Please complete the hCaptcha to continue"
    blocked = await runtime.markdown(TENANT, sid, lease)
    assert blocked["status"] == "blocked"
    assert blocked["markdown"] == ""


async def test_runtime_tables_csv_and_selector(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = BASE
    session.page.html = TABLE_HTML

    result = await runtime.tables(TENANT, sid, lease, format="csv", selector="div.data")
    assert result["status"] == "ok"
    assert result["format"] == "csv"
    assert result["count"] == 1
    assert result["csv"].startswith("Item,Price,\r\nWidget,USD,9.99\r\n")
    assert result["csv_truncated"] is False

    default = await runtime.tables(TENANT, sid, lease)
    assert default["format"] == "json"
    assert "csv" not in default

    with pytest.raises(BrowserActionRejected):
        await runtime.tables(TENANT, sid, lease, format="xml")
    with pytest.raises(BrowserActionRejected):
        await runtime.tables(TENANT, sid, lease, selector="div[")


async def test_runtime_links_and_html_selector(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = BASE
    session.page.html = (
        "<html><body><nav><a href='/a'>A</a></nav><main><a href='/c'>C</a></main></body></html>"
    )

    links = await runtime.links(TENANT, sid, lease, selector="main")
    assert [link["href"] for link in links["links"]] == ["https://example.com/c"]
    assert links["selector"] == "main"

    scoped = await runtime.html(TENANT, sid, lease, selector="nav")
    assert scoped["html"] == "<nav><a href=\"/a\">A</a></nav>"
    assert scoped["selector"] == "nav"

    with pytest.raises(BrowserActionRejected):
        await runtime.links(TENANT, sid, lease, selector="a[")
    with pytest.raises(BrowserActionRejected):
        await runtime.html(TENANT, sid, lease, selector="a[")


async def test_runtime_extract_accepts_mapping_schema(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = BASE
    session.page.html = NESTED_HTML
    schema = {
        "container": "div.catalog",
        "items": {
            "selector": "li.item",
            "all": True,
            "fields": {"name": "a", "price": {"selector": ".price", "type": "number"}},
        },
    }
    result = await runtime.extract(TENANT, sid, lease, schema)
    assert result["status"] == "ok"
    assert result["records"][0]["items"][0] == {"name": "Widget", "price": 1299.5}
