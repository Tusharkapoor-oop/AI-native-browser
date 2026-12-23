from __future__ import annotations

import pytest

from weblens.errors import ErrCode, WebLensError
from weblens.extract.html import (
    extract_html,
    extract_meta,
    extract_plain,
)

ARTICLE = """
<!doctype html>
<html lang="en">
<head>
  <title>Asyncio Timeout Guide</title>
  <meta name="author" content="Ada Example">
  <meta property="og:site_name" content="Example Docs">
  <meta property="article:published_time" content="2026-09-01T10:00:00Z">
  <meta property="article:modified_time" content="2026-09-02T10:00:00Z">
  <link rel="canonical" href="https://docs.example/asyncio">
  <script type="application/ld+json">
    {"datePublished":"2026-09-01","dateModified":"2026-09-02","author":{"name":"LD Author"}}
  </script>
</head>
<body>
  <nav>Skip to content | Sign in | Newsletter</nav>
  <aside>Related links widget</aside>
  <article>
    <h1>Asyncio Timeout Guide</h1>
    <p>This guide explains how to bound asynchronous work in Python without
    leaking tasks. It covers cancellation, deadlines, and cleanup.</p>
    <h2>Timeouts</h2>
    <p>asyncio.timeout() returns an asynchronous context manager. When the
    deadline expires it cancels the current task and converts cancellation
    into a TimeoutError that the caller can handle.</p>
    <p>Always prefer a timeout over an unbounded wait, because an unbounded
    wait can stall a whole queue and hide failures from operators.</p>
  </article>
  <footer>Privacy Policy | Terms of Service | All rights reserved</footer>
</body>
</html>
"""


def test_extract_html_keeps_content_and_metadata():
    doc = extract_html(ARTICLE, "https://docs.example/asyncio", include_links=True)
    assert doc.title == "Asyncio Timeout Guide"
    assert doc.author == "Ada Example"
    assert doc.sitename == "Example Docs"
    assert doc.date_iso() == "2026-09-01"
    assert doc.updated == "2026-09-02T10:00:00Z"
    assert doc.canonical_url == "https://docs.example/asyncio"
    assert doc.language == "en"
    assert doc.page_type == "article"
    assert "asyncio.timeout()" in doc.text
    assert "TimeoutError" in doc.text
    assert "Skip to content" not in doc.text
    assert "Privacy Policy" not in doc.text
    assert "window.secret" not in doc.text
    assert "\u200b" not in doc.text


def test_extract_meta_reads_json_ld_date():
    html = (
        "<html><head><title>T</title>"
        '<script type="application/ld+json">{"datePublished":"2026-08-07"}</script>'
        "</head></html>"
    )
    meta = extract_meta(html)
    assert meta.title == "T"
    assert meta.published == "2026-08-07"


def test_extract_meta_reads_json_ld_list_type_and_camelcase_dates():
    html = (
        "<html><head><title>List LD</title>"
        '<script type="application/ld+json">'
        '[{"@type": ["Article", "NewsArticle"], "datePublished": "2026-07-01", '
        '"dateModified": "2026-07-02", "author": [{"name": "List Author"}]}]'
        "</script></head><body><p>body</p></body></html>"
    )
    meta = extract_meta(html)
    assert meta.published == "2026-07-01"
    assert meta.updated == "2026-07-02"
    assert meta.author == "List Author"


def test_extract_plain_sets_title_and_sha():
    doc = extract_plain("Body text", "https://example.com/x", title="X")
    assert doc.title == "X"
    assert doc.text == "Body text"
    assert len(doc.sha256) == 64


@pytest.fixture
def settings(tmp_path):
    from weblens.config import Settings

    return Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        allow_browser=False,
        search_providers="ddg",
    )


def test_extract_html_flags_javascript_shell():
    shell = (
        "<html><head><title>App</title></head><body>"
        "<div id='root'></div><noscript>enable javascript to continue</noscript>"
        "</body></html>"
    )
    doc = extract_html(shell, "https://app.example/")
    assert "javascript_required" in doc.warnings
    assert "low_content" in doc.warnings


def test_sanitize_html_removes_boilerplate():
    html = """
    <html><body>
    <header>Site header</header>
    <nav>Menu</nav>
    <main><p>Real content paragraph.</p></main>
    <footer>Footer</footer>
    <aside class="sidebar ads">Ad</aside>
    <form><input><button>GO</button></form>
    <div style="display:none">invisible</div>
    <div aria-hidden="true">hidden</div>
    <!-- comment -->
    </body></html>
    """
    doc = extract_html(html, "https://example.com/page")
    assert "Real content paragraph" in doc.text
    assert "Site header" not in doc.text
    assert "Menu" not in doc.text
    assert "Footer" not in doc.text
    assert "Ad" not in doc.text
    assert "invisible" not in doc.text
    assert "hidden" not in doc.text


def test_page_type_classification():
    docs = """
    <html><body>
    <nav aria-label="main">Menu</nav>
    <h1>Documentation</h1>
    <details><summary>Details</summary></details>
    <p>Content.</p>
    </body></html>
    """
    doc = extract_html(docs, "https://example.com/docs")
    assert doc.page_type == "documentation"

    index = '<html><body><div class="archive listing pagination">Index page</div></body></html>'
    doc = extract_html(index, "https://example.com/index")
    assert doc.page_type == "index"

    unknown = "<html><body><p>Just a plain page.</p></body></html>"
    doc = extract_html(unknown, "https://example.com/plain")
    assert doc.page_type == "unknown"


def test_paywall_detection_raises():
    html = """
    <html><body>
    <p>This article is premium. Please subscribe to read more.</p>
    </body></html>
    """
    with pytest.raises(WebLensError) as exc:
        extract_html(html, "https://pay.example/")
    assert exc.value.code == ErrCode.PAYWALL


def test_extract_meta_returns_canonical_and_language():
    html = '<html lang="fr"><head><title>T</title><meta property="og:site_name" content="Site"><link rel="canonical" href="https://c.example/x"></head></html>'
    meta = extract_meta(html, url="https://c.example/x")
    assert meta.language == "fr"
    assert meta.canonical_url == "https://c.example/x"
    assert meta.site_name == "Site"
