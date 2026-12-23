"""Tests for raw-content output: markdown passthrough and markdown->text flattening.

``include_raw_content`` is the Tavily-parity "give me the cleaned document,
LLM-ready" switch. It reuses the existing ``full`` extraction path so the token
budget, cache and injection scanning all still apply. ``raw_format="text"``
additionally flattens markdown, which is the part with real edge cases: links,
images, fenced code, emphasis and nested markup all have to survive without
losing the words.
"""

from __future__ import annotations

import pytest

from weblens.service import _markdown_to_text


# --------------------------------------------------------------------------- #
# structure is removed, words are kept
# --------------------------------------------------------------------------- #
def test_headings_keep_their_text_and_lose_the_marker():
    out = _markdown_to_text("## Installation\n\nRun the installer.")
    assert out.startswith("Installation")
    assert "#" not in out
    assert "Run the installer." in out


@pytest.mark.parametrize("marker", ["*", "_", "**", "__"])
def test_emphasis_markers_are_removed(marker):
    out = _markdown_to_text(f"this is {marker}important{marker} text")
    assert out == "this is important text"


def test_bullet_markers_are_removed():
    out = _markdown_to_text("- alpha\n- beta\n- gamma")
    assert out == "alpha\nbeta\ngamma"


def test_blockquote_markers_are_removed():
    assert _markdown_to_text("> quoted") == "quoted"


def test_fenced_code_keeps_the_code_body():
    out = _markdown_to_text("```python\nprint('hi')\n```")
    assert "print('hi')" in out
    assert "```" not in out


def test_inline_code_keeps_its_content():
    assert _markdown_to_text("call `parse()` now") == "call parse() now"


def test_horizontal_rules_are_dropped():
    assert _markdown_to_text("before\n\n---\n\nafter") == "before\n\nafter"


# --------------------------------------------------------------------------- #
# links and images — the reference must not be silently lost
# --------------------------------------------------------------------------- #
def test_link_keeps_label_and_target():
    out = _markdown_to_text("see [the docs](https://example.com/a) please")
    assert "the docs" in out
    assert "https://example.com/a" in out


def test_relative_anchor_link_keeps_target():
    out = _markdown_to_text("[jump](#section-two)")
    assert "](" not in out
    assert "#section-two" in out


def test_image_alt_text_is_preserved():
    out = _markdown_to_text("![a diagram](https://example.com/x.png)")
    assert "a diagram" in out


def test_image_without_alt_text_leaves_no_debris():
    out = _markdown_to_text("![](https://example.com/x.png)")
    assert "](" not in out


def test_literal_brackets_survive():
    """A text that merely contains '](' must not be treated as a link."""
    assert _markdown_to_text("odd ]( text") == "odd ]( text"


# --------------------------------------------------------------------------- #
# whitespace and degenerate input
# --------------------------------------------------------------------------- #
def test_blank_line_runs_are_collapsed():
    out = _markdown_to_text("a\n\n\n\n\nb")
    assert out == "a\n\nb"


def test_trailing_whitespace_is_stripped():
    assert _markdown_to_text("a   \nb   ") == "a\nb"


@pytest.mark.parametrize("empty", ["", "   ", "\n\n", "\t"])
def test_degenerate_input_returns_empty(empty):
    assert _markdown_to_text(empty) == ""


def test_crlf_is_normalised():
    assert "\r" not in _markdown_to_text("a\r\nb")


def test_mixed_document_end_to_end():
    raw = """# Guide

Intro with **bold** and a [link](https://e.example/p).

- one
- two

```py
x = 1
```

> note
"""
    out = _markdown_to_text(raw)
    for word in ("Guide", "Intro", "bold", "link", "one", "two", "x = 1", "note"):
        assert word in out
    for token in ("**", "```", "# ", "- one", "> note"):
        assert token not in out
