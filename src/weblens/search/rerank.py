"""Deterministic multi-signal reranking for fused search results.

The ``Reranker`` combines lexical overlap, sparse term coverage, authority
tier, recency decay and exact-phrase match into a single score. Scoring is
fully deterministic: no ML model, no stochastic weights, and no floating-point
variability beyond Python's default double precision.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from ..lexical import STOPWORDS, query_terms, tokenize
from ..urls import host_of, registrable_domain
from .base import Hit
from .options import NEWS_HOST_MARKERS, SearchOptions, host_matches, parse_published_date
from .relevance import host_matches_entities, is_official_host, query_entity_stems


@dataclass(frozen=True, slots=True)
class RerankWeights:
    """Signal weights for the composite reranking score.

    All weights are additive. A higher score means a better result.
    """

    lexical: float = 0.35
    sparse: float = 0.25
    authority: float = 0.20
    recency: float = 0.15
    exact_phrase: float = 0.30
    news_host: float = 0.10


@dataclass(frozen=True, slots=True)
class _HitFeatures:
    authority: float
    host: str
    published_date: date | None


class Reranker:
    """Score and re-rank a list of ``Hit`` objects deterministically.

    The ranker is stateless. Pass a ``SearchOptions`` instance to enable
    topic-aware (e.g. news host preference) and recency-aware scoring.
    """

    # Authority tiers match the familiar domain preferences from the router.
    _TIER_1 = {
        "docs.python.org",
        "developer.mozilla.org",
        "learn.microsoft.com",
        "github.com",
        "python.org",
        "go.dev",
        "nodejs.org",
        "rust-lang.org",
        "postgresql.org",
        "sqlite.org",
        "openai.com",
        "anthropic.com",
        "nvidia.com",
        "aws.amazon.com",
        "cloud.google.com",
    }
    _TIER_2 = {
        "stackoverflow.com",
        "stackexchange.com",
        "wikipedia.org",
        "arxiv.org",
        "rfc-editor.org",
        "ietf.org",
        "w3.org",
        "nature.com",
        "science.org",
    }

    def __init__(self, weights: RerankWeights | None = None, options: SearchOptions | None = None):
        self.weights = weights or RerankWeights()
        self.options = options or SearchOptions()
        self._today = date.today()

    def _authority(self, url: str, entities: set[str] | frozenset[str] = frozenset()) -> float:
        host = host_of(url).lower().strip(".")
        if any(host == d or host.endswith("." + d) for d in self._TIER_1):
            return 1.0
        # A host whose label carries a named entity from the query is strong
        # evidence for this question (apple.com, mistral.ai, nobelprize.org),
        # even when a generic encyclopedia page repeats more query words.
        if entities and host_matches_entities(host, set(entities)):
            return 1.2
        if any(host == d or host.endswith("." + d) for d in self._TIER_2):
            return 0.6
        if is_official_host(host):
            return 0.9
        if host.startswith(("docs.", "developer.", "documentation.", "api.")):
            return 0.5
        return 0.0

    def _features(self, hit: Hit, entities: set[str] | frozenset[str] = frozenset()) -> _HitFeatures:
        return _HitFeatures(
            authority=self._authority(hit.url, entities),
            host=host_of(hit.url).lower().strip("."),
            published_date=parse_published_date(hit.date),
        )

    def _published(self, hit: Hit) -> date | None:
        # Prefer the structured hit.date; fall back to parsing the snippet.
        parsed = parse_published_date(hit.date)
        if parsed is not None:
            return parsed
        return parse_published_date(hit.snippet)

    def _lexical_score(self, hit: Hit, query_tokens: list[str]) -> float:
        if not query_tokens:
            return 0.0
        haystack = f"{hit.title} {hit.snippet}"
        tokens = set(tokenize(haystack))
        hits = sum(1 for t in query_tokens if t in tokens)
        return hits / len(query_tokens)

    def _sparse_score(self, hit: Hit, query_tokens: list[str]) -> float:
        """BM25-like sparse score using logarithmic length normalization."""
        text = f"{hit.title} {hit.snippet}"
        tokens = tokenize(text)
        if not tokens:
            return 0.0
        freq: dict[str, int] = {}
        for t in tokens:
            freq[t] = freq.get(t, 0) + 1
        score = 0.0
        avg_len = max(1.0, 60.0)  # fixed average snippet length
        length = max(1.0, float(len(tokens)))
        k1, b = 1.5, 0.75
        for term in query_tokens:
            tf = freq.get(term, 0)
            if tf == 0:
                continue
            # Simplified IDF: 1 + log((N - n + 0.5) / (n + 0.5)) with fixed N.
            idf = 1.0 + math.log(2.0)
            denom = tf + k1 * (1.0 - b + b * (length / avg_len))
            score += idf * (tf * (k1 + 1.0)) / denom
        # Normalize to roughly [0, 1].
        return min(1.0, score / (len(query_tokens) or 1))

    def _recency_score(self, hit: Hit) -> float:
        d = self._published(hit)
        if d is None:
            return 0.0
        age_days = (self._today - d).days
        if age_days < 0:
            return 0.0
        if age_days <= 7:
            return 1.0 - age_days / 7.0
        if age_days <= 30:
            return 0.6 - (age_days - 7) / 23.0 * 0.4
        if age_days <= 365:
            return 0.2 - (age_days - 30) / 335.0 * 0.15
        return 0.0

    def _exact_phrase_score(self, hit: Hit, phrases: list[str]) -> float:
        if not phrases:
            return 0.0
        text = re.sub(r"\s+", " ", f"{hit.title} {hit.snippet}".lower())
        matches = sum(1 for p in phrases if p.lower() in text)
        return matches / len(phrases)

    def _news_host_score(self, hit: Hit) -> float:
        if self.options.topic != "news":
            return 0.0
        host = host_of(hit.url).lower().strip(".")
        return 1.0 if host_matches(host, NEWS_HOST_MARKERS) else 0.0

    def score(self, hit: Hit, query: str) -> float:
        """Compute a composite score for ``hit`` against ``query``."""
        terms, phrases = query_terms(query)
        # Drop stopwords from the term list so the lexical score is not padded.
        query_tokens = [t for t in terms if t not in STOPWORDS and len(t) > 1]

        lexical = self._lexical_score(hit, query_tokens) if query_tokens else 0.0
        sparse = self._sparse_score(hit, query_tokens) if query_tokens else 0.0
        authority = self._authority(hit.url, query_entity_stems(query))
        recency = self._recency_score(hit)
        exact = self._exact_phrase_score(hit, phrases)
        news = self._news_host_score(hit)

        w = self.weights
        total = (
            w.lexical * lexical
            + w.sparse * sparse
            + w.authority * authority
            + w.recency * recency
            + w.exact_phrase * exact
            + w.news_host * news
        )
        return round(total, 6)

    def rank(
        self,
        hits: Iterable[Hit],
        query: str,
        *,
        k: int | None = None,
        dedupe_url: bool = True,
    ) -> list[Hit]:
        """Return ``hits`` sorted by composite score, highest first.

        ``k`` limits the returned list. ``dedupe_url`` removes duplicate
        canonical URLs while keeping the highest-scored occurrence.
        """
        scored: list[tuple[float, int, Hit]] = []
        seen: set[str] = set()
        for idx, hit in enumerate(hits):
            if dedupe_url:
                key = registrable_domain(hit.url) + hit.url.split("?", 1)[0]
                # Keep the first occurrence (highest score processed so far).
                if key in seen:
                    continue
                seen.add(key)
            s = self.score(hit, query)
            scored.append((s, idx, hit))
        scored.sort(key=lambda t: (-t[0], t[1]))
        ranked = [t[2] for t in scored]
        if k is not None and k > 0:
            return ranked[:k]
        return ranked
