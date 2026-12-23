from __future__ import annotations

from weblens.extract.models import DocumentMetadata, ExtractedDocument
from weblens.extract.quality import score_document


def _doc(markdown: str) -> ExtractedDocument:
    return ExtractedDocument(
        metadata=DocumentMetadata(title="T", url="https://example.com"),
        markdown=markdown,
    )


def test_score_empty_document():
    score = score_document(_doc(""))
    assert score.score == 0.0


def test_score_prefers_dense_prose():
    article = _doc(
        "# Title\n\nFirst paragraph with multiple sentences. "
        "Second sentence continues the thought. "
        "Third sentence wraps up the paragraph.\n\n"
        "# Section\n\nAnother paragraph here. It has two sentences."
    )
    score = score_document(article)
    assert score.score >= 0.6
    assert score.paragraph_continuity > 0
    assert score.heading_coverage > 0
    assert 0 <= score.score <= 1


def test_score_penalizes_link_farms():
    link_farm = _doc(
        "[one two three](https://example.com/1) [four five six](https://example.com/2) "
        "[seven eight nine](https://example.com/3)"
    )
    score = score_document(link_farm)
    # All visible words are inside link labels; only punctuation separates them.
    # The score is reduced by the anchor-dominated text_anchor_ratio.
    assert score.score < score.density


def test_score_round_trip_in_new_model():
    legacy = ExtractedDocument(
        metadata=DocumentMetadata(title="Legacy", url="https://example.com"),
        markdown="# H\n\nSome body text.",
    )
    score = score_document(legacy)
    assert score.score > 0


def test_score_fields_are_healthy():
    score = score_document(_doc("Plain text without much structure."))
    assert 0 <= score.density <= 1
    assert 0 <= score.text_anchor_ratio <= 1
    assert 0 <= score.heading_coverage <= 1
    assert 0 <= score.paragraph_continuity <= 1
    assert 0 <= score.list_penalty <= 1
