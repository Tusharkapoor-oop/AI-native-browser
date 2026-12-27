"""Regression tests: lxml proxy identity must not be keyed by ``id()``.

lxml frees an element proxy as soon as its last reference goes away and the next
proxy can reuse the same memory address. Keying de-duplication on
``id(element)`` therefore dropped links and tables depending on allocator
state (observed as a 200-card extract losing links and a 12-table page
returning 5 tables). The helpers must hold the proxies and compare with ``is``.
"""

from __future__ import annotations

from weblens.browser.pagemeta import extract_links, extract_tables

BASE = "https://example.com/page"
LINKS_HTML = (
    "<html><body>"
    '<a href="/a">A</a><a href="/b">B</a><a href="/c">C</a>'
    '<a href="https://external.example.org/x">X</a>'
    "</body></html>"
)
TABLES_HTML = (
    "<html><body>"
    + "".join(
        f"<table><caption>T{i}</caption><tr><th>A</th><th>B</th></tr><tr><td>{i}</td><td>2</td></tr></table>"
        for i in range(12)
    )
    + "</body></html>"
)


def test_extract_links_keeps_every_anchor_across_repeated_calls() -> None:
    expected = [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
        "https://external.example.org/x",
    ]
    for _ in range(50):
        result = extract_links(LINKS_HTML, BASE)
        assert [link["href"] for link in result["links"]] == expected
        assert result["count"] == 4
        assert result["total_http_links"] == 4
        assert result["truncated"] is False


def test_extract_tables_keeps_every_table_across_repeated_calls() -> None:
    for _ in range(50):
        result = extract_tables(TABLES_HTML)
        assert result["count"] == 12
        assert [table["caption"] for table in result["tables"]] == [f"T{i}" for i in range(12)]


def test_overlapping_selector_roots_do_not_double_count_links() -> None:
    nested = (
        "<html><body><div class='outer'><a href='/1'>1</a>"
        "<div class='inner'><a href='/2'>2</a></div></div></body></html>"
    )
    result = extract_links(nested, BASE, selector="div")
    assert [link["href"] for link in result["links"]] == ["https://example.com/1", "https://example.com/2"]
    assert result["total_http_links"] == 2
