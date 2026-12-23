from __future__ import annotations

from weblens.extract.passages import _sentence_dedupe, build_chunks, select_passages


def test_sentence_dedupe_removes_exact_duplicates():
    text = (
        "The quick brown fox jumps over the lazy dog. "
        "The quick brown fox jumps over the lazy dog! "
        "Something completely different happens here. "
        "The quick brown fox leaps over the lazy dog."
    )
    deduped = _sentence_dedupe(text)
    assert "Something completely different happens here" in deduped
    assert "The quick brown fox jumps over the lazy dog" in deduped


def test_sentence_dedupe_preserves_single_unique_text():
    text = "Only one sentence exists in this block."
    deduped = _sentence_dedupe(text)
    assert deduped == text


def test_build_chunks_token_count_populated():
    text = "# Title\n\nAlpha beta gamma delta epsilon zeta eta theta. " * 20
    chunks = build_chunks(text)
    assert chunks
    for c in chunks:
        assert c.token_count > 0
        assert text[c.start : c.end] == c.text


def test_select_passages_preserves_spans_after_dedup():
    text = (
        "## Timeouts\n\n"
        "asyncio.timeout() returns an asynchronous context manager. "
        "It cancels the current task when deadline expires.\n\n"
        "## Unrelated\n\n"
        "This section talks about colors and music only.\n"
    )
    passages, cov = select_passages(text, "asyncio.timeout context manager")
    assert cov > 0
    assert passages
    for p in passages:
        assert text[p.start : p.end] == p.text


def test_select_passages_no_query_reaches_tail():
    blocks = [f"Paragraph {i} contains routine operational text for the page. " + "filler " * 20 for i in range(60)]
    tail = "The final marker for reaching the document tail is TAIL-MARKER-9."
    text = "\n\n".join(blocks) + f"\n\n{tail}"
    passages, _ = select_passages(text, None, max_passages=4)
    assert any("TAIL-MARKER-9" in p.text for p in passages)
