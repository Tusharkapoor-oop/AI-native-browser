from __future__ import annotations

from weblens.search.render import (
    MAX_SNIPPET_CHARS,
    render,
    render_markdown,
    render_text,
)
from weblens.tokens import count_json_tokens, count_tokens


def payload(**overrides):
    base = {
        "status": "ok",
        "q": "python 3.14 release notes",
        "n": 2,
        "ms": 412,
        "res": [
            {
                "t": "What's New In Python 3.14",
                "u": "https://docs.python.org/3/whatsnew/3.14.html",
                "s": "This article explains the new features in Python 3.14.",
                "d": "2026-10-07",
            },
            {
                "t": "Python Release",
                "u": "https://www.python.org/downloads/release/python-3140/",
                "s": "Python 3.14.0 is the newest major release.",
            },
        ],
    }
    base.update(overrides)
    return base


def test_markdown_has_header_links_snippets_and_dates():
    out = render_markdown(payload())

    assert out.startswith("# python 3.14 release notes")
    assert "2 results  412 ms" in out
    assert "1. [What's New In Python 3.14](https://docs.python.org/3/whatsnew/3.14.html)" in out
    assert "  2026-10-07" in out
    assert "  This article explains the new features in Python 3.14." in out
    assert out.endswith("\n")
    assert not out.endswith("\n\n")


def test_markdown_escapes_link_text_and_destination():
    out = render_markdown(
        payload(
            res=[
                {
                    "t": "C++ [draft] *notes* | #1",
                    "u": "https://example.com/a (b)/x",
                    "s": "body",
                }
            ]
        )
    )

    assert r"\[draft\]" in out
    assert r"\*notes\*" in out
    assert r"\#1" in out
    assert "https://example.com/a%20%28b%29/x" in out


def test_markdown_clips_long_snippets_on_a_word_boundary():
    long_snippet = " ".join(["token"] * 200)
    out = render_markdown(payload(res=[{"t": "t", "u": "https://e.com", "s": long_snippet}]))

    body = out.splitlines()[-1].strip()
    assert len(body) <= MAX_SNIPPET_CHARS + 1
    assert body.endswith("…")
    assert "tok…" not in body


def test_markdown_accepts_long_field_names():
    out = render_markdown(
        payload(
            res=[
                {
                    "title": "Long form",
                    "url": "https://example.com/long",
                    "snippet": "long key snippet",
                    "date": "2026-01-02",
                }
            ]
        )
    )

    assert "[Long form](https://example.com/long)" in out
    assert "2026-01-02" in out
    assert "long key snippet" in out


def test_markdown_reports_warnings_failures_and_filters():
    out = render_markdown(
        payload(
            warn=["provider_degraded:bing", "deadline_cut:yahoo"],
            fail={"mwmbl": "timeout"},
            opts={"topic": "news", "time_range": "day", "start_date": None},
        )
    )

    assert "warnings: provider_degraded:bing, deadline_cut:yahoo" in out
    assert "failed: mwmbl=timeout" in out
    assert "filters: topic=news, time_range=day" in out


def test_markdown_empty_and_error_states():
    assert "No results." in render_markdown(payload(res=[]))
    assert "No results (status: partial)." in render_markdown(payload(res=[], status="partial"))


def test_markdown_drops_malformed_rows_instead_of_crashing():
    out = render_markdown(payload(res=["not a dict", {}, {"t": "ok", "u": "https://e.com"}]))  # type: ignore[list-item]

    assert out.count("ok") >= 1
    assert "[ok](https://e.com)" in out
    assert "https://e.com" in out


def test_text_format_contains_no_markdown_links():
    out = render_text(payload())

    assert "](http" not in out
    assert "https://docs.python.org/3/whatsnew/3.14.html" in out
    assert "1. What's New In Python 3.14" in out


def test_render_is_deterministic():
    assert render_markdown(payload()) == render_markdown(payload())
    assert render_text(payload()) == render_text(payload())


def test_render_dispatch_and_unknown_format():
    assert render(payload(), "markdown") == render_markdown(payload())
    assert render(payload(), "text") == render_text(payload())

    try:
        render(payload(), "yaml")
    except ValueError as exc:
        assert "yaml" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("unknown format must raise")


def test_markdown_is_cheaper_than_json_for_the_same_results():
    data = payload()

    markdown_tokens = count_tokens(render_markdown(data))
    json_tokens = count_json_tokens(data)

    assert markdown_tokens < json_tokens, (markdown_tokens, json_tokens)
