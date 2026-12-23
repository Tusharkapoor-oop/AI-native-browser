"""Content-quality scoring for extracted documents."""

from __future__ import annotations

import math
import re

from .models import ContentScore, ExtractedDocument

WORD = re.compile(r"\b[\w'-]+\b", re.UNICODE)
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$", re.MULTILINE)
LINK = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
LIST_LINE = re.compile(r"^[\s]*[-*+][\s+]", re.MULTILINE)
PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")


def _paragraphs(text: str) -> list[str]:
    """Return non-empty paragraphs after stripping headings and list markers."""
    out: list[str] = []
    for block in PARAGRAPH_SPLIT.split(text):
        block = block.strip()
        if not block:
            continue
        block = HEADING.sub("", block)
        block = LIST_LINE.sub("", block)
        if block:
            out.append(block)
    return out


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in re.finditer(r"(?<=[.!?])\s+(?=[A-Z0-9#])", text):
        spans.append((pos, m.start()))
        pos = m.end()
    if pos < len(text):
        spans.append((pos, len(text)))
    return spans


def score_document(doc: ExtractedDocument) -> ContentScore:
    """Heuristic quality score for an extracted document.

    Score components:
    * density             - text length / total token surface (prefer tight prose).
    * text_anchor_ratio   - fraction of words that are NOT link text.
    * heading_coverage    - fraction of paragraphs preceded by a heading.
    * paragraph_continuity- average sentences per paragraph.
    * list_penalty        - markdown list lines relative to prose.
    """
    text = doc.markdown
    if not text.strip():
        return ContentScore(
            density=0.0,
            text_anchor_ratio=0.0,
            heading_coverage=0.0,
            paragraph_continuity=0.0,
            list_penalty=0.0,
            score=0.0,
        )

    clean = re.sub(r"[\s\n#*|\-]+", " ", text)
    total_tokens = max(1, len(clean.split()))
    text_len = max(1, len(text.strip()))

    density = text_len / (text_len + total_tokens * 0.5)
    density = min(1.0, density)

    words = WORD.findall(text)
    link_labels = {m.group(1).strip() for m in LINK.finditer(text)}
    link_words = set()
    for label in link_labels:
        link_words.update(WORD.findall(label))
    link_word_set = {w.lower() for w in link_words}
    non_link = [w for w in words if w.lower() not in link_word_set]
    # Count link label words relative to all words; exact-vs-label overlap
    # reported by text_anchor_ratio should drop when most words come from links.
    text_anchor_ratio = len(non_link) / max(1, len(words))

    headings = HEADING.findall(text)
    heading_count = len(headings)
    pars = _paragraphs(text)
    heading_coverage = min(1.0, heading_count / max(1, len(pars)))

    sentence_counts: list[int] = []
    for p in pars:
        sents = _sentence_spans(p)
        sentence_counts.append(len(sents))
    avg_sents = sum(sentence_counts) / max(1, len(sentence_counts))
    paragraph_continuity = min(1.0, avg_sents / 5.0)

    list_lines = len(LIST_LINE.findall(text))
    prose_lines = max(1, len(pars))
    list_penalty = min(1.0, list_lines / (list_lines + prose_lines))

    raw = (
        0.35 * density
        + 0.25 * text_anchor_ratio
        + 0.15 * (1.0 - math.pow(1.0 - heading_coverage, 2))
        + 0.15 * paragraph_continuity
        + 0.10 * (1.0 - list_penalty)
    )
    score = max(0.0, min(1.0, raw))
    return ContentScore(
        density=round(density, 4),
        text_anchor_ratio=round(text_anchor_ratio, 4),
        heading_coverage=round(heading_coverage, 4),
        paragraph_continuity=round(paragraph_continuity, 4),
        list_penalty=round(list_penalty, 4),
        score=round(score, 4),
    )
