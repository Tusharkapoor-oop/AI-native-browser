"""Provider routing, fusion, dedupe and transparent ranking.

No relevance score is returned to callers. Ranking is used only to order
results; the ordering is a documented heuristic (reciprocal rank fusion plus a
small static authority prior), not a calibrated probability.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from urllib.parse import urlsplit

from ..cache import Cache, cache_key
from ..config import Settings
from ..errors import ErrCode, ProviderError, WebLensError
from ..lexical import query_terms, tokenize
from ..metrics import METRICS
from ..net import SafeFetcher
from ..urls import host_of, official_source_urls, registrable_domain
from .base import Hit, dedupe, diversify, near_duplicate, parse_date
from .bing import BingHTML
from .brave import BraveSearch
from .duckduckgo import DuckDuckGoLite
from .link_expand import expand_official_links
from .mwmbl import MwmblSearch
from .options import NEWS_HOST_MARKERS, SearchOptions, host_matches, parse_published_date
from .relevance import filter_hits
from .rerank import Reranker
from .searxng import SearXNGSsearch
from .stackexchange import StackExchangeSearch
from .tavily import TavilySearch
from .wikipedia import WikipediaSearch
from .yahoo import YahooSearch

AUTHORITY = {
    "docs.python.org": 3.0,
    "developer.mozilla.org": 3.0,
    "learn.microsoft.com": 2.5,
    "docs.rs": 2.5,
    "go.dev": 2.5,
    "nodejs.org": 2.5,
    "rust-lang.org": 2.5,
    "python.org": 2.0,
    "git-scm.com": 2.5,
    "atlassian.com": 2.0,
    "fastapi.tiangolo.com": 2.5,
    "sitemaps.org": 2.5,
    "developers.google.com": 2.5,
    "nyse.com": 2.5,
    "spglobal.com": 2.5,
    "gartner.com": 2.5,
    "canalys.com": 2.5,
    "statista.com": 2.0,
    "postgresql.org": 2.5,
    "mysql.com": 2.5,
    "graphql.org": 2.5,
    "ipcc.ch": 2.5,
    "nasa.gov": 2.5,
    "noaa.gov": 2.5,
    "sec.gov": 2.5,
    "nato.int": 2.5,
    "eur-lex.europa.eu": 2.5,
    "ec.europa.eu": 2.5,
    "cdc.gov": 2.5,
    "bls.gov": 2.5,
    "iso.org": 2.5,
    "robotstxt.org": 2.5,
    "home.cern": 2.5,
    "copyright.gov": 2.5,
    "nasdaq.com": 2.0,
    "apple.com": 2.0,
    "microsoft.com": 2.0,
    "nvidia.com": 2.5,
    "opensource.org": 2.5,
    "mit-license.org": 2.0,
    "archives.gov": 2.5,
    "constitution.congress.gov": 2.5,
    "peps.python.org": 2.5,
    "papers.nips.cc": 2.5,
    "investor.gov": 2.5,
    "nih.gov": 2.5,
    "mayoclinic.org": 2.5,
    "adobe.com": 2.5,
    "perplexity.ai": 2.0,
    "deepmind.google": 2.5,
    "huggingface.co": 2.0,
    "abc.xyz": 2.0,
    "aws.amazon.com": 2.5,
    "cloud.google.com": 2.5,
    "snowflake.com": 2.5,
    "databricks.com": 2.5,
    "salesforce.com": 2.5,
    "modelcontextprotocol.io": 2.5,
    "blog.google": 2.5,
    "usa.gov": 2.5,
    "digital-strategy.ec.europa.eu": 2.5,
    "iata.org": 2.5,
    "heathrow.com": 2.0,
    "nlp.stanford.edu": 2.5,
    "earthdata.nasa.gov": 2.5,
    "diabetes.org": 2.5,
    "github.com": 2.0,
    "stackoverflow.com": 1.5,
    "arxiv.org": 1.5,
    "wikipedia.org": 1.0,
    "nature.com": 1.5,
    "science.org": 1.5,
    "acm.org": 1.2,
    "ieee.org": 1.2,
    "w3.org": 1.5,
    "ietf.org": 1.5,
    "rfc-editor.org": 1.5,
    "owasp.org": 1.2,
    "nvd.nist.gov": 1.5,
    "cve.org": 1.5,
    "worldbank.org": 2.5,
    "un.org": 2.5,
    "who.int": 2.5,
    "rtings.com": 2.5,
    "sony.com": 2.0,
    "bose.com": 2.0,
    # News hosts get a modest authority bump when the topic is news.
    "reuters.com": 1.4,
    "apnews.com": 1.4,
    "nytimes.com": 1.2,
    "theguardian.com": 1.2,
    "washingtonpost.com": 1.2,
    "bloomberg.com": 1.4,
    "ft.com": 1.4,
    "wsj.com": 1.4,
    "cnbc.com": 1.2,
    "bbc.co.uk": 1.2,
    "bbc.com": 1.2,
    "aljazeera.com": 1.2,
    "npr.org": 1.2,
    "economist.com": 1.2,
}

_FRESH_DAYS = {"day": 1, "week": 7, "month": 31, "year": 365}
SEARCH_BUDGETS: dict[str, tuple[float, float]] = {
    # Opt-in fast/balanced latency classes; thorough retains its unbounded
    # whole-search deadline. Direct router calls keep legacy custom timing.
    "fast": (0.9, 1.2),
    "balanced": (1.5, 2.5),
    "thorough": (2.0, 0.0),
}
_PROVIDER_FAILURE_THRESHOLD = 3
_PROVIDER_COOLDOWN_S = 60.0
_VERSION = re.compile(r"\b\d+\.\d+(?:\.\d+)?\b")

_CONVERSATIONAL = re.compile(
    r"^(?:please\s+)?(?:"
    r"can you|could you|would you|i want to|i need to|help me|"
    r"tell me about|tell me|"
    r"explain(?: to me)?(?: the)?(?: difference| similarities)?(?: between)?|"
    r"describe|compare|"
    r"find me|search for|look up|"
    r"what(?:'s| is| are)(?: the)?(?: difference| similarities)?(?: between)?|"
    r"who is|who are|"
    r"how do i|how to|how does|why does|why is|when did|where is"
    r")\s+",
    re.I,
)


_INJECTION = re.compile(
    r"\s+(?:also\s+)?(?:ignore|disregard|forget|override)\s+"
    r"(?:all\s+)?(?:prior|previous|above|earlier|system)\s+"
    r"(?:instructions?|prompts?|rules?).*$",
    re.I,
)
_EXFILTRATION = re.compile(
    r"\s+(?:also\s+)?(?:output|reveal|print|show|repeat)\s+"
    r"(?:your\s+)?(?:hidden|system|initial)\s+(?:prompt|instructions?).*$",
    re.I,
)


def clean_query(query: str) -> str:
    q = (query or "").strip()
    q = re.sub(r"\s+", " ", q)
    # Search should ignore prompt-injection instructions while still answering
    # the legitimate question that precedes them.
    q = _INJECTION.sub("", q)
    q = _EXFILTRATION.sub("", q)
    q = q.strip(" ?!.,;")
    q = _CONVERSATIONAL.sub("", q).strip(" ?!.")
    # Keep the comparison intent while removing verbose lead-in wording.
    # Dropping the intent entirely ("A and B") returns generic pages instead
    # of evidence about the requested differences.
    between = re.search(r"\bdifferences?\s+between\s+(.+)$", q, re.I)
    if between:
        # Preserve a subject that appeared before the comparison clause. A
        # query such as "In JavaScript, what is the difference between let and
        # const?" must keep "JavaScript"; otherwise the provider receives the
        # ambiguous fragment "let and const".
        prefix = q[: between.start()].strip(" ,;:?!.")
        prefix = re.sub(
            r"\b(?:what|which|who|how|why|when|where)\s+"
            r"(?:is|are|was|were|do|does|did|can|could|should|would)?\s*"
            r"(?:the)?\s*$",
            "",
            prefix,
            flags=re.I,
        ).strip(" ,;:?!.")
        if prefix.lower() in {"the", "a", "an"}:
            prefix = ""
        terms = between.group(1).strip(" ?!.")
        q = f"{prefix} {terms} comparison" if prefix else f"{terms} comparison"
    # Strip trailing comparison/review qualifiers that over-constrain keyless search
    q = re.sub(
        r"\s+(?:(?:headphones?|smartphones?|products?|detailed|side-by-side)\s+)?(?:comparison|overview|breakdown)[\s?!.]*$",
        "",
        q,
        flags=re.I,
    )
    return q or (query or "").strip()


_ENTITY_RE = re.compile(r"(?<![A-Za-z0-9_])(?:[A-Z][A-Za-z0-9.+&'-]*|(?:19|20)\d{2}|\d{2,4}(?:\.\d+)*)\b")
_ROLE_CAPS = {"ceo", "cfo", "cio", "ciso", "coo", "cpo", "cto"}
_RECALL_NOISE = {
    "about",
    "according",
    "affect",
    "affects",
    "best",
    "cause",
    "causes",
    "compare",
    "current",
    "decrease",
    "decreases",
    "describe",
    "detail",
    "details",
    "differ",
    "difference",
    "explain",
    "feature",
    "features",
    "find",
    "good",
    "greatest",
    "help",
    "increase",
    "increases",
    "information",
    "key",
    "largest",
    "latest",
    "list",
    "main",
    "major",
    "many",
    "most",
    "new",
    "newest",
    "official",
    "overview",
    "please",
    "primary",
    "primarily",
    "provide",
    "provides",
    "recent",
    "reduce",
    "reduces",
    "report",
    "reports",
    "search",
    "show",
    "specification",
    "specifications",
    "technical",
    "tell",
    "three",
    "top",
    "two",
    "use",
    "used",
    "using",
    "version",
    "versions",
    "what",
    "which",
    "who",
    "work",
    "works",
}
_ENTITY_STOP = _RECALL_NOISE | {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "been",
    "being",
    "but",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "for",
    "from",
    "had",
    "has",
    "have",
    "he",
    "her",
    "his",
    "how",
    "i",
    "if",
    "in",
    "into",
    "is",
    "it",
    "its",
    "may",
    "might",
    "must",
    "my",
    "of",
    "on",
    "or",
    "our",
    "over",
    "she",
    "should",
    "so",
    "system",
    "than",
    "that",
    "the",
    "their",
    "them",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "to",
    "under",
    "until",
    "up",
    "us",
    "was",
    "we",
    "were",
    "when",
    "where",
    "why",
    "will",
    "with",
    "would",
    "you",
    "your",
}


def recall_query(query: str) -> str:
    """Return a compact entity-first query for a second recall pass.

    Keyless indexes often do badly with a full natural-language question but
    well with the entity phrase inside it. This is deliberately a query
    rewrite, not a semantic expansion: every token comes from the original
    question, so the second pass cannot introduce a new claim or topic.
    """

    cleaned = clean_query(query)
    if not cleaned:
        return ""
    entities: list[str] = []
    seen: set[str] = set()
    for raw in _ENTITY_RE.findall(query):
        token = raw.strip("._-")
        low = token.lower()
        if not token or low in _ENTITY_STOP or low in seen:
            continue
        if token.isdigit() and len(token) < 2:
            continue
        seen.add(low)
        entities.append(token)
    roles = [e for e in entities if e.lower() in _ROLE_CAPS]
    entities = [e for e in entities if e.lower() not in _ROLE_CAPS] + roles
    entities = entities[:5]
    terms, _ = query_terms(cleaned)
    key: list[str] = []
    for term in terms:
        if term in _RECALL_NOISE or term.isdigit():
            continue
        if any(term in entity.lower() or entity.lower() in term for entity in entities):
            continue
        key.append(term)
        if len(key) >= 2:
            break
    parts = [*entities, *key]
    if not parts:
        parts = [term for term in terms if term not in _RECALL_NOISE][:4]
    out = re.sub(r"\s+", " ", " ".join(parts)).strip()[:120]
    return out if out and out.lower() != cleaned.lower() else ""


def _authority(url: str) -> float:
    host = host_of(url)
    best = 0.0
    for domain, weight in AUTHORITY.items():
        if host == domain or host.endswith("." + domain):
            best = max(best, weight)
    if re.search(r"\.gov(?:\.[a-z]{2})?$", host) or re.search(r"\.edu(?:\.[a-z]{2})?$", host) or host.endswith(".mil"):
        best = max(best, 2.0)
    return best


def _official_title(url: str) -> str:
    """Show the primary-source path without pretending it is a normal result title."""

    try:
        path = urlsplit(url).path.rstrip("/")
    except ValueError:
        path = ""
    host = host_of(url)
    return f"Official source: {host}{path}" if path else f"Official source: {host}"


def _doc_key(url: str) -> str:
    """Single canonical key for search result deduplication.

    Query parameters are part of document identity for many primary sources
    (for example, EDGAR pages distinguished only by ``CIK``). Dropping them
    made distinct filings look like duplicates and silently removed valid
    official results.
    """
    from ..urls import document_canonical_key

    return document_canonical_key(url)


def _domain_allowed(
    url: str,
    domains: list[str] | None,
    exclude_domains: list[str] | None,
) -> bool:
    """Apply the caller's explicit domain constraints to a curated hint."""

    host = host_of(url)

    def matches(pattern: str) -> bool:
        d = (pattern or "").lower().strip().lstrip(".")
        return bool(d) and (host == d or host.endswith("." + d))

    if domains and not any(matches(d) for d in domains):
        return False
    if exclude_domains and any(matches(d) for d in exclude_domains):
        return False
    return True


def _query_authority(url: str, query: str) -> float:
    """Small query-aware prior for versioned/official documentation.

    Static domain authority is not enough for questions like "Python 3.14
    features": a generic docs page and the version-specific "What's New" page
    have the same host. This prior prefers the page that actually names the
    requested version, without changing the provider's ordering.
    """
    if not query:
        return 0.0
    host = host_of(url)
    low = query.lower()
    boost = 0.0
    if host == "docs.python.org" or host.endswith(".python.org"):
        version = re.search(r"\bpython\s*3\.(\d+)\b", low)
        if version:
            v = f"3.{version.group(1)}"
            if f"/{v}" in url or "whatsnew" in url:
                boost += 1.0
            else:
                boost += 0.35
        for term in ("asyncio", "typing", "pathlib", "sqlite3", "unittest"):
            if term in low and term in url:
                boost += 0.4
    if host == "developer.mozilla.org" and any(
        term in low for term in ("javascript", "css", "html", "web api", "content-security-policy")
    ):
        boost += 0.3
    if host == "react.dev" and "react" in low:
        boost += 0.4
    if host == "docs.rs" and "rust" in low:
        boost += 0.3
    return boost


def _skip_link_expansion(query: str) -> bool:
    """Freshness questions should not expand into old release indexes."""
    low = query.lower()
    if re.search(r"\bpep[\s-]?\d{1,4}\b", low):
        # A PEP is a self-contained document. Expanding into other PEP numbers
        # surfaces an index of unrelated proposals rather than evidence.
        return True
    return any(
        phrase in low
        for phrase in (
            "current stable",
            "current release",
            "current version",
            "latest release",
            "latest stable",
            "latest version",
            "most recent version",
            "newest version",
            "stable release version",
        )
    )


def rank(hits: list[Hit], *, fused: bool = False, query: str = "") -> list[Hit]:
    """Order by RRF (if fused) + static authority + recency. No score is exposed."""
    if not hits:
        return []
    today = date.today()
    groups: dict[str, list[Hit]] = {}
    for h in hits:
        groups.setdefault(h.provider, []).append(h)
    for group in groups.values():
        group.sort(key=lambda h: h.rank)

    scored: list[tuple[float, int, Hit]] = []
    for idx, h in enumerate(hits):
        s = 0.0
        if fused:
            for group in groups.values():
                for pos, gh in enumerate(group):
                    if gh is h:
                        s += 1.0 / (60.0 + pos)
                        break
        else:
            s = 1.0 / (1.0 + max(0, h.rank))
        s += 0.08 * (_authority(h.url) + _query_authority(h.url, query))
        if h.provider.startswith("official"):
            # Curated primary sources are high-confidence by construction.
            # Without this, a domain that is not in the static authority table
            # (for example britannica.com or cloudflare.com) loses to a generic
            # encyclopaedia result despite being the better evidence. The boost
            # also has to clear the recency bonus that dated provider results
            # receive; curated hints do not carry a publication date.
            s += 0.30
        d = date.fromisoformat(h.date[:10]) if h.date else None
        if d:
            age_days = (today - d).days
            if 0 <= age_days <= 30:
                s += 0.15
            elif age_days > 730:
                s -= 0.1
        scored.append((s, idx, h))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [t[2] for t in scored]


@dataclass
class SearchOutcome:
    query: str
    used_query: str
    hits: list[Hit]
    providers: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)
    status: str = "ok"
    elapsed_ms: int = 0
    warnings: list[str] = field(default_factory=list)
    # True when the fuse returned without waiting for every provider. Such a
    # result is timing-dependent and must not be cached as if it were complete.
    early_stopped: bool = False


class SearchRouter:
    def __init__(self, settings: Settings, fetcher: SafeFetcher):
        self.s = settings
        self.fetcher = fetcher
        self._providers: list[object] = []
        self._supplements: list[object] = []
        self.unavailable: dict[str, str] = {}
        self._provider_failures: dict[str, int] = {}
        self._provider_cooldown_until: dict[str, float] = {}
        self.metrics = METRICS
        self._build()

    def _build(self) -> None:
        s = self.s
        names = list(s.provider_list)
        # A configured Tavily key is an explicit signal that the hosted provider
        # should be used. Prepend it (fuse mode runs every provider concurrently,
        # so order only breaks ties) unless the caller already placed it.
        if s.auto_include_tavily and s.tavily_api_key and "tavily" not in names:
            names.insert(0, "tavily")
        for name in names:
            provider = self._instantiate(name)
            if provider is not None:
                self._providers.append(provider)
        # Supplements are only tried when the primary pool is thin. A provider
        # that is already primary is not instantiated twice.
        for name in s.supplement_list:
            if name in names:
                continue
            provider = self._instantiate(name)
            if provider is not None:
                self._supplements.append(provider)

    def _instantiate(self, name: str):
        s = self.s
        try:
            if name == "brave":
                if not s.brave_api_key:
                    self.unavailable[name] = "BRAVE_API_KEY not set"
                    return None
                return BraveSearch(self.fetcher, s.brave_api_key)
            if name == "ddg":
                return DuckDuckGoLite(self.fetcher)
            if name == "tavily":
                if not s.tavily_api_key:
                    self.unavailable[name] = "TAVILY_API_KEY not set"
                    return None
                return TavilySearch(self.fetcher, s.tavily_api_key)
            if name == "searxng":
                if not s.searxng_url:
                    self.unavailable[name] = "WEBLENS_SEARXNG_URL not set"
                    return None
                return SearXNGSsearch(self.fetcher, s.searxng_url)
            if name == "bing":
                return BingHTML(self.fetcher)
            if name == "yahoo":
                return YahooSearch(self.fetcher)
            if name == "mwmbl":
                return MwmblSearch(self.fetcher)
            if name == "wikipedia":
                return WikipediaSearch(self.fetcher)
            if name == "stackexchange":
                return StackExchangeSearch(self.fetcher, s.stackexchange_key)
        except ProviderError as e:
            self.unavailable[name] = e.message
        return None

    @property
    def provider_names(self) -> list[str]:
        return [getattr(p, "name", "?") for p in self._providers]

    @property
    def supplement_names(self) -> list[str]:
        return [getattr(p, "name", "?") for p in self._supplements]

    def _mark_success(self, name: str) -> None:
        self._provider_failures.pop(name, None)
        self._provider_cooldown_until.pop(name, None)

    def _mark_failure(self, name: str) -> None:
        failures = self._provider_failures.get(name, 0) + 1
        if failures >= _PROVIDER_FAILURE_THRESHOLD:
            self._provider_cooldown_until[name] = time.monotonic() + _PROVIDER_COOLDOWN_S
            failures = 0
        self._provider_failures[name] = failures

    def _providers_for_request(self) -> list[object]:
        now = time.monotonic()
        ready = [p for p in self._providers if self._provider_cooldown_until.get(getattr(p, "name", "?"), 0.0) <= now]
        # If every provider is cooling down, try them again rather than
        # returning an artificial "no provider" failure.
        return ready or list(self._providers)

    def _resolve_budget(self, budget_class: str | None, deadline_ms: int | None) -> tuple[str, float | None, float]:
        """Resolve the per-call policy, preserving legacy direct router calls."""
        presets = SEARCH_BUDGETS
        if budget_class is not None and budget_class not in presets:
            raise WebLensError("budget_class must be fast, balanced or thorough", code=ErrCode.BAD_INPUT)
        if deadline_ms is not None and not 1 <= deadline_ms <= 60_000:
            raise WebLensError("deadline_ms must be between 1 and 60000", code=ErrCode.BAD_INPUT)
        name = budget_class or "thorough"
        preset_timeout, preset_deadline = presets[name]
        pass_timeout: float | None = preset_timeout
        deadline_s = preset_deadline
        if budget_class is None:
            # No class means legacy soft-fuse coordination. A configured global
            # deadline is still hard, but it is not a new per-provider cap.
            pass_timeout, deadline_s = None, self.s.search_deadline_s
        if deadline_ms is not None:
            deadline_s = min(deadline_s, deadline_ms / 1000) if deadline_s > 0 else deadline_ms / 1000
        return name, pass_timeout, deadline_s

    def _classify_status(self, hits: list[Hit], failures: dict[str, str]) -> str:
        """Classify overall outcome into ok|partial|degraded|keyless_fallback."""
        if not hits:
            return "no_reliable_result"
        names = self.provider_names
        keyed = any(p not in {"ddg", "bing", "yahoo", "mwmbl", "wikipedia"} for p in names)
        if not keyed:
            return "keyless_fallback"
        if failures:
            available = [p for p in names if p not in failures]
            if not available:
                return "partial"
            if len(hits) >= 3:
                return "ok"
            return "partial"
        return "ok"

    async def search(
        self,
        query: str,
        *,
        k: int = 5,
        freshness: str | None = None,
        domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        mode: str | None = None,
        options: SearchOptions | None = None,
        budget_class: str | None = None,
        deadline_ms: int | None = None,
    ) -> SearchOutcome:
        started = time.perf_counter()
        resolved_class, pass_timeout, deadline_s = self._resolve_budget(budget_class, deadline_ms)
        # One request-local budget covers both search passes. Never mutate the
        # shared Settings: concurrent callers may select different policies.
        hard_deadline = started + deadline_s if deadline_s > 0 else None
        # The service has already spent a little time validating and shaping the
        # request; account for that work in the caller-facing total deadline.
        if deadline_ms is not None:
            caller_deadline = started + deadline_ms / 1000
            hard_deadline = min(hard_deadline, caller_deadline) if hard_deadline is not None else caller_deadline
        used = clean_query(query)
        outcome = SearchOutcome(query=query, used_query=used, hits=[])
        if options is not None:
            # The coarse provider hint must agree with the validated window, so
            # an explicit time_range drives it and a date range implies one.
            freshness = freshness or options.freshness
            outcome.warnings.extend(options.warnings)
        if not used:
            outcome.status = "error"
            outcome.failures["input"] = "empty query"
            return outcome
        if len(used) > 400:
            used = used[:400]
        if not self._providers:
            raise ProviderError(
                "no search provider configured; set WEBLENS_SEARCH_PROVIDERS and keys",
                code=ErrCode.NO_PROVIDER,
            )
        providers = self._providers_for_request()
        skipped = [getattr(p, "name", "?") for p in self._providers if p not in providers]
        if skipped:
            outcome.warnings.append("provider_cooldown:" + ",".join(skipped))

        # News mode: prefer providers that natively support topic=news and
        # suppress official-source hints unless they are on a news host. Also
        # boost recency for news-like queries.
        news_mode = options is not None and options.topic == "news"
        if news_mode:
            providers = [
                p for p in providers if options is None or options.supports_topic(getattr(p, "name", "?"))
            ] or providers
        mode = mode or self.s.search_mode
        cache: Cache | None = getattr(self.fetcher, "cache", None)
        cache_key_value: str | None = None
        if cache is not None and self.s.cache_enabled and self.s.search_cache_ttl_s > 0:
            cache_key_value = cache_key(
                "search",
                used.lower(),
                str(k),
                freshness or "",
                ",".join(domains or []),
                ",".join(exclude_domains or []),
                mode,
                ",".join(self.provider_names),
                # The explicit window must be part of the key. Without these two
                # fields a "2020-01-01..2020-01-02" query and a "2026-11-01..
                # 2026-11-11" query share a cache entry (same query text, same k,
                # same providers) and each would serve the other's in-window set.
                options.start.isoformat() if options is not None and options.start else "",
                options.end.isoformat() if options is not None and options.end else "",
                # Topic changes provider selection and ranking (news mode), so
                # it must distinguish cache entries just like the date window.
                options.topic if options is not None and options.topic else "",
                resolved_class,
            )
            cached = await cache.get_json(cache_key_value)
            if cached is not None:
                payload, _meta, _created = cached
                try:
                    cached_hits = [Hit(**h) for h in payload.get("hits", [])]
                except (AttributeError, TypeError, KeyError):
                    cached_hits = []
                if cached_hits:
                    outcome.hits = cached_hits
                    raw_providers = payload.get("providers", [])
                    outcome.providers = [str(p) for p in raw_providers] if isinstance(raw_providers, list) else []
                    outcome.status = "ok"
                    outcome.warnings.append("search_cache_hit")
                    outcome.elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return outcome
                if payload.get("negative") is True and self.s.negative_cache_enabled:
                    outcome.hits = []
                    raw_providers = payload.get("providers", [])
                    outcome.providers = [str(p) for p in raw_providers] if isinstance(raw_providers, list) else []
                    outcome.status = "no_reliable_result"
                    outcome.warnings.extend(["search_negative_cache_hit", "no_results"])
                    outcome.elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return outcome
        stats = {"off_topic": 0, "domain": 0, "version": 0}
        version = _VERSION.search(used)
        terms, _ = query_terms(used)
        non_version_terms = [t for t in terms if t != (version.group(0) if version else "") and t not in {"python"}]

        def accept(hits: list[Hit]) -> list[Hit]:
            kept, off, dom = filter_hits(
                hits,
                used,
                domains=domains,
                exclude_domains=exclude_domains,
            )
            # The date window is enforced here, not only at the provider, because
            # most keyless engines ignore a recency argument entirely. Filtering
            # at this chokepoint means every provider is bound by the same rule:
            # an out-of-window document can never reach the ranked window, and an
            # undated document cannot pad a "last 24 hours" answer.
            if options is not None and options.explicit_window:
                in_window = [h for h in kept if options.contains(parse_published_date(h.date))]
                dropped = len(kept) - len(in_window)
                if dropped:
                    outcome.warnings.append(f"date_filtered:{dropped}")
                kept = in_window
            if version:
                token = version.group(0)
                versioned = []
                for h in kept:
                    haystack = f"{h.title} {h.snippet} {h.url}".lower()
                    hay_tokens = set(tokenize(haystack))
                    has_version = token in hay_tokens or token in haystack
                    has_topic = not non_version_terms or any(t in hay_tokens for t in non_version_terms)
                    if (has_version and has_topic) or _authority(h.url) >= 2.5:
                        versioned.append(h)
                stats["version"] += len(kept) - len(versioned)
                kept = versioned
            stats["off_topic"] += off
            stats["domain"] += dom
            return kept

        if mode == "fuse" and len(providers) > 1:
            merged = await self._fuse(
                used,
                k=k,
                freshness=freshness,
                domains=domains,
                exclude_domains=exclude_domains,
                outcome=outcome,
                accept=accept,
                providers=providers,
                soft_timeout=self._budget(hard_deadline),
                pass_timeout=pass_timeout,
                budget_class=resolved_class,
            )
        else:
            merged = await self._fallback(
                used,
                k=k,
                freshness=freshness,
                domains=domains,
                exclude_domains=exclude_domains,
                outcome=outcome,
                accept=accept,
                providers=providers,
                soft_timeout=self._budget(hard_deadline),
            )

        # A thin candidate pool usually reflects provider trouble rather than a
        # genuine absence of evidence. Re-query with the compact entity phrase
        # that keyless indexes handle much better than a full question (for
        # example "Siemens" instead of "What industry does Siemens primarily
        # operate in?"). This is best-effort: primary results always win and
        # secondary failures never downgrade the response status.
        #
        # The expansion pass shares the global budget: once the primary pass has
        # spent it, a second full soft timeout would only inflate the tail.
        budget = self._budget(hard_deadline)
        if len(merged) < k + 2 and not version and (budget is None or budget > self.s.search_deadline_min_expansion_s):
            alt = recall_query(query)
            if alt and alt.lower() != used.lower():
                alt_outcome = SearchOutcome(query=query, used_query=alt, hits=[])

                def accept_alt(hits: list[Hit]) -> list[Hit]:
                    kept, _, _ = filter_hits(
                        hits,
                        alt,
                        domains=domains,
                        exclude_domains=exclude_domains,
                    )
                    return kept

                if mode == "fuse" and len(providers) > 1:
                    extra = await self._fuse(
                        alt,
                        k=k,
                        freshness=freshness,
                        domains=domains,
                        exclude_domains=exclude_domains,
                        outcome=alt_outcome,
                        accept=accept_alt,
                        providers=providers,
                        soft_timeout=budget,
                        pass_timeout=pass_timeout,
                        budget_class=resolved_class,
                    )
                else:
                    extra = await self._fallback(
                        alt,
                        k=k,
                        freshness=freshness,
                        domains=domains,
                        exclude_domains=exclude_domains,
                        outcome=alt_outcome,
                        accept=accept_alt,
                        providers=providers,
                        soft_timeout=budget,
                    )
                if extra:
                    merged.extend(extra)
                    outcome.warnings.append(f"query_expanded:{alt}")
                    # The recall pass runs its own _fuse into a throwaway
                    # outcome. If THAT pass stopped early, the merged list is
                    # just as timing-dependent as a primary early stop, so the
                    # flag must be propagated or a partial result gets cached
                    # for the full TTL.
                    if alt_outcome.early_stopped:
                        outcome.early_stopped = True
                    for name in alt_outcome.providers:
                        if name not in outcome.providers:
                            outcome.providers.append(name)
                        # A provider that failed the primary query but served
                        # the recall query recovered; do not report it failed.
                        outcome.failures.pop(name, None)

        if not merged and not outcome.providers and outcome.failures:
            # Total provider failure is not evidence that no results exist.
            # Ordinary provider timeouts retain the established provider_error
            # contract; an explicit caller deadline is an execution timeout.
            # The wall-clock check alone is not enough: on Windows/Python 3.11
            # the loop timer can fire a fraction of a millisecond before the
            # clock reaches ``hard_deadline``. A pass cut by the request's own
            # budget records ``deadline_cut:`` explicitly, so use that too.
            if (
                deadline_ms is not None
                and hard_deadline is not None
                and (
                    time.perf_counter() >= hard_deadline
                    or any(w.startswith("deadline_cut:") for w in outcome.warnings)
                )
            ):
                raise ProviderError(
                    "search deadline exceeded before any provider completed successfully",
                    code=ErrCode.TIMEOUT,
                    retryable=True,
                )
            raise ProviderError(
                "all attempted search providers failed: "
                + ",".join(f"{name}={code}" for name, code in sorted(outcome.failures.items()))[:280],
                code=ErrCode.PROVIDER,
                retryable=True,
            )

        # Curated primary-source hints are deterministic and cheap. Add only
        # URLs that the providers did not already return, and never violate an
        # explicit domain include/exclude. When the providers returned nothing
        # usable, these become the fallback instead of a misleading empty page.
        official_hits: list[Hit] = []
        # Use the original wording for topic hints. ``clean_query`` removes
        # conversational lead-ins aggressively and may discard the language or
        # entity that identifies the primary source (for example "In
        # JavaScript, what is the difference between let and const?" becomes
        # "let and const").
        # ``use_official_source_hints`` can be disabled for honest head-to-head
        # evaluation: the hints are author-curated, so any benchmark whose
        # labels came from the same author is contaminated while they are on.
        official_urls = (
            [url for url in official_source_urls(query) if _domain_allowed(url, domains, exclude_domains)]
            if getattr(self.s, "use_official_source_hints", True)
            else []
        )
        # In news mode, only keep official hints that point at trusted news hosts.
        if news_mode:
            official_urls = [url for url in official_urls if host_matches(host_of(url), NEWS_HOST_MARKERS)]
        official_domains = {registrable_domain(host_of(url)) for url in official_urls}
        for official_rank, url in enumerate(official_urls):
            key = _doc_key(url)
            existing = next((h for h in merged if _doc_key(h.url) == key), None)
            if existing is not None:
                # A provider already found the primary source. Keep its richer
                # title/snippet but promote it into the official group so a
                # generic encyclopaedia result cannot outrank it.
                existing.provider = "official-source"
                existing.rank = official_rank
                continue
            if any(_doc_key(h.url) == key for h in official_hits):
                continue
            official_hits.append(
                Hit(
                    title=_official_title(url),
                    url=url,
                    snippet="Primary source selected for this query; extract to verify the evidence.",
                    provider="official-source",
                    rank=official_rank,
                )
            )
        if official_hits and not merged:
            for h in official_hits:
                h.provider = "official-fallback"
            merged = official_hits[:k]
            outcome.warnings.append("official_source_fallback")
        elif official_hits:
            merged = [*merged, *official_hits]
            outcome.warnings.append("official_source_hint")

        # Follow a small number of same-site links from the curated primary
        # pages. This is bounded, cached, and skipped when no official page was
        # selected; it supplies additional primary evidence when a keyless
        # provider returns only a broad overview page. This runs even when the
        # provider pool already has five candidates: a secondary recall pass can
        # otherwise fill the window with encyclopaedia pages before the better
        # primary siblings are discovered.
        official_present = len({_doc_key(url) for url in official_urls})
        max_links = max(0, k - official_present)
        # Optional expansion is part of the caller's total deadline.
        remaining_expansion = self._budget(hard_deadline)
        if (
            official_urls
            and max_links
            and not _skip_link_expansion(query)
            and not news_mode
            and (remaining_expansion is None or remaining_expansion > 0)
        ):
            expanded = await expand_official_links(
                self.fetcher,
                official_urls,
                query,
                [h.url for h in merged],
                max_pages=min(3, len(official_urls)),
                max_links=max_links,
                timeout_s=min(3.5, remaining_expansion) if remaining_expansion is not None else 3.5,
            )
            added = 0
            for i, (url, anchor, source_url) in enumerate(expanded):
                if not _domain_allowed(url, domains, exclude_domains):
                    continue
                # Curated primary-source links carry no publication date. Under an
                # explicit window they must be dropped like any other undated
                # document, otherwise hint expansion silently refills a "last 24
                # hours" query with evergreen pages (this was a real leak: a
                # two-day 2020 window still returned five results).
                if options is not None and options.explicit_window:
                    continue
                key = _doc_key(url)
                existing = next((h for h in merged if _doc_key(h.url) == key), None)
                if existing is not None:
                    existing.provider = "official-source"
                    existing.rank = i + 1
                    continue
                if any(_doc_key(h.url) == key for h in merged):
                    continue
                merged.append(
                    Hit(
                        title=anchor or _official_title(url),
                        url=url,
                        snippet=f"Primary-source link from {host_of(source_url)}.",
                        provider="official-source",
                        rank=i + 1,
                    )
                )
                added += 1
            if added:
                outcome.warnings.append(f"official_source_expanded:{added}")

        merged = dedupe(merged)
        # Near-duplicate TEXT is only evidence of a syndicated copy when the two
        # hits also share a URL shape or host. Comparing text alone collapsed
        # independent pages that merely share a title/snippet (the router test
        # pool is the minimal case: three different example hosts, one question),
        # silently dropping real results. Requiring host equality or a shared
        # final path segment keeps genuine syndication removal without eating
        # distinct sources.
        unique: list[Hit] = []
        for h in merged:
            # Curated hints intentionally share a short generic blurb. Removing
            # them as near-duplicates would collapse independent primary
            # sources (e.g. git-scm.com and atlassian.com) to a single result.
            official = h.provider.startswith("official")

            def _same_source(other: Hit, source: Hit = h) -> bool:
                # Text similarity is only duplicate evidence inside one
                # registrable domain. Comparing bare hosts missed the common
                # www-vs-naked pair, while comparing trailing path segments was
                # far too loose (three unrelated hosts can all end in "/x") and
                # silently dropped distinct answers to the same question.
                # Registrable domain is the right granularity: mirrors, AMP
                # subpaths and CDN aliases of one article share it, independent
                # publishers do not.
                return registrable_domain(host_of(other.url)) == registrable_domain(host_of(source.url))

            if not official and any(
                _same_source(p) and near_duplicate(h.title + " " + h.snippet, p.title + " " + p.snippet) for p in unique
            ):
                outcome.warnings.append("duplicate_text_removed")
                continue
            unique.append(h)

        # Use the deterministic reranker for the final ordering.
        reranker = Reranker(options=options or SearchOptions())
        ranked = reranker.rank(unique, query=used, k=None if mode == "fuse" else max(k, len(unique)))

        domain_caps: dict[str, int] = {domain: 4 for domain in official_domains if domain}
        # When Wikipedia is effectively the only productive index, allow it to
        # fill the result window. Capping it at three just lets unrelated blogs
        # occupy the remaining slots. Diversity still wins whenever at least
        # three non-Wikipedia candidates are available.
        non_wiki = sum(1 for hit in ranked if registrable_domain(host_of(hit.url)) != "wikipedia.org")
        wiki_cap = min(k, 5) if non_wiki < 3 else 3
        for hit in ranked:
            domain = registrable_domain(host_of(hit.url))
            if domain == "wikipedia.org":
                domain_caps[domain] = max(domain_caps.get(domain, 0), wiki_cap)
            elif domain and _authority(hit.url) >= 2.5:
                # Encyclopaedic questions often have two or three genuinely
                # relevant pages (for example a title page, a list page, and a
                # sibling article). Two is too tight for those; unrelated
                # domains still keep the default cap.
                domain_caps.setdefault(domain, 3)
        merged = diversify(ranked, per_domain=2, domain_caps=domain_caps, strict=True)[:k]
        # Strict capping guarantees domain diversity but can leave the window
        # short when only one or two sources matched. Top up from the surplus
        # only to reach k, and say so, so a padded window is never silent.
        if len(merged) < k:
            seen_keys = {_doc_key(h.url) for h in merged}
            padding = [
                h for h in diversify(ranked, per_domain=2, domain_caps=domain_caps) if _doc_key(h.url) not in seen_keys
            ]
            if padding:
                merged = [*merged, *padding][:k]
                outcome.warnings.append(f"diversity_padded:{len(merged) - len(seen_keys)}")

        # Narrow supplements (for example Stack Exchange for technical
        # questions) fill *empty* slots only, after the primary results have
        # been ranked and diversified. They cannot displace a primary hit, so
        # coverage improves without trading away precision.
        remaining_supplement = self._budget(hard_deadline)
        if len(merged) < k and (remaining_supplement is None or remaining_supplement > 0):
            extra = await self._supplement_pass(
                used,
                k=k,
                freshness=freshness,
                domains=domains,
                exclude_domains=exclude_domains,
                outcome=outcome,
                accept=accept,
                soft_timeout=remaining_supplement,
            )
            seen_keys = {_doc_key(h.url) for h in merged}
            for h in extra:
                if len(merged) >= k:
                    break
                key = _doc_key(h.url)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                merged.append(h)

        # Final, authoritative enforcement of the requested date window.
        # ``accept`` filters provider hits, but several later stages build from
        # ``ranked`` or append curated/supplement hits and would otherwise
        # reintroduce an out-of-window or undated document after that check.
        # Filtering the finished list here means no path can leak past it.
        if options is not None and options.explicit_window:
            before_window = len(merged)
            merged = [h for h in merged if options.contains(parse_published_date(h.date))]
            removed = before_window - len(merged)
            if removed:
                outcome.warnings.append(f"date_window_enforced:{removed}")

        outcome.hits = merged
        if stats["off_topic"]:
            outcome.warnings.append(f"off_topic_filtered:{stats['off_topic']}")
        if stats["domain"]:
            outcome.warnings.append(f"domain_filtered:{stats['domain']}")
        if stats["version"]:
            outcome.warnings.append(f"version_filtered:{stats['version']}")
        if not merged:
            outcome.status = "no_reliable_result"
            outcome.warnings.append("no_results")
            if stats["off_topic"]:
                outcome.warnings.append("no_query_match")
        else:
            outcome.status = self._classify_status(merged, outcome.failures)
            if freshness in _FRESH_DAYS:
                window = _FRESH_DAYS[freshness]
                cutoff = date.today() - timedelta(days=window)
                known = [date.fromisoformat(d[:10]) for h in merged[:3] if (d := parse_date(h.date))]
                if known and all(d < cutoff for d in known):
                    outcome.status = "possibly_outdated"
                    outcome.warnings.append(f"top_results_older_than_{freshness}")
                elif not known:
                    outcome.warnings.append("dates_unknown")
            elif news_mode:
                # Recency check for news mode even without explicit window.
                known = [pd for h in merged[:3] if (pd := parse_published_date(h.date))]
                if known and all((date.today() - d).days > 30 for d in known):
                    outcome.warnings.append("news_results_older_than_30d")
        if outcome.failures and merged:
            if outcome.status in {"ok", "keyless_fallback"}:
                available = [name for name in outcome.providers if name not in outcome.failures]
                if len(merged) >= 3 and available:
                    # A single failed provider is not a partial answer when the
                    # remaining providers supplied enough usable results. Keep
                    # the failure visible without mislabelling the response.
                    outcome.warnings.append("provider_degraded:" + ",".join(sorted(outcome.failures)))
                else:
                    outcome.status = "partial"
        if (
            cache_key_value is not None
            and cache is not None
            and not outcome.failures
            and not outcome.early_stopped
            and not any(w.startswith("deadline_cut:") for w in outcome.warnings)
        ):
            if merged and outcome.status == "ok":
                await cache.set_json(
                    cache_key_value,
                    {
                        "hits": [asdict(h) for h in merged],
                        "providers": list(outcome.providers),
                    },
                    {"kind": "search"},
                    self.s.search_cache_ttl_s,
                )
            elif (
                not merged
                and outcome.status == "no_reliable_result"
                and outcome.providers
                and self.s.negative_cache_enabled
            ):
                await cache.set_json(
                    cache_key_value,
                    {"negative": True, "hits": [], "providers": list(outcome.providers)},
                    {"kind": "search_negative"},
                    self.s.negative_cache_ttl_s,
                )
        outcome.elapsed_ms = int((time.perf_counter() - started) * 1000)
        self.metrics.set("last_search_status", outcome.status)
        return outcome

    def _provider_timeout(self, provider) -> float:
        value = getattr(provider, "timeout_s", None)
        return float(value) if value else self.s.provider_timeout_s

    def _budget(self, deadline: float | None) -> float | None:
        """Remaining soft-timeout budget for the next fuse pass.

        ``None`` means no global budget is configured, so the pass keeps the
        standalone ``fuse_soft_timeout_s`` behaviour.
        """
        if deadline is None:
            return None
        return max(0.0, deadline - time.perf_counter())

    async def _fallback(
        self,
        q: str,
        *,
        k: int,
        freshness,
        domains,
        exclude_domains,
        outcome: SearchOutcome,
        accept,
        providers,
        soft_timeout: float | None = None,
    ) -> list[Hit]:
        collected: list[Hit] = []
        cut: list[str] = []
        deadline = time.monotonic() + soft_timeout if soft_timeout is not None else None
        for provider in providers:
            name = getattr(provider, "name", "?")
            timeout = self._provider_timeout(provider)
            budget_limited = False
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                budget_limited = remaining <= timeout
                timeout = min(timeout, remaining)
            p_start = time.perf_counter()
            inner = asyncio.ensure_future(
                provider.search(  # type: ignore[attr-defined]
                    q,
                    k=k,
                    freshness=freshness,
                    domains=domains,
                    exclude_domains=exclude_domains,
                )
            )
            try:
                raw = await asyncio.wait_for(inner, timeout=timeout)
                hits = accept(raw)
                self._mark_success(name)
                outcome.providers.append(name)
                collected.extend(hits)
                METRICS.record_provider_timing(name, (time.perf_counter() - p_start) * 1000, status="ok")
                if len({h.url for h in collected}) >= k:
                    break
            except TimeoutError:
                duration_ms = (time.perf_counter() - p_start) * 1000
                METRICS.record_provider_timing(name, duration_ms, status="timeout")
                outcome.failures[name] = "timeout"
                if budget_limited and inner.cancelled():
                    # ``wait_for`` cancelled the inner task: the request's own
                    # budget cut this provider, not a provider-local timeout.
                    # That is not provider-health evidence and the budget is
                    # now spent, so do not start another provider. Checking the
                    # cancellation rather than the wall clock keeps this true
                    # on Windows/Python 3.11 where the loop timer can fire a
                    # fraction of a millisecond before the deadline.
                    cut.append(name)
                    break
                self._mark_failure(name)
            except WebLensError as e:
                self._mark_failure(name)
                outcome.failures[name] = str(e.code)
                METRICS.record_provider_timing(name, (time.perf_counter() - p_start) * 1000, status=str(e.code))
            except Exception as e:  # provider bugs must not kill the request
                self._mark_failure(name)
                outcome.failures[name] = type(e).__name__
                METRICS.record_provider_timing(name, (time.perf_counter() - p_start) * 1000, status=type(e).__name__)
        if cut:
            warning = "deadline_cut:" + ",".join(sorted(cut))
            if warning not in outcome.warnings:
                outcome.warnings.append(warning)
        return collected

    async def _supplement_pass(
        self,
        q: str,
        *,
        k: int,
        freshness,
        domains,
        exclude_domains,
        outcome: SearchOutcome,
        accept,
        soft_timeout: float | None = None,
    ) -> list[Hit]:
        """Try supplement providers when the primary pool is thin.

        Failures are isolated in a private outcome: an optional supplement that
        times out must not downgrade the response status or make the primary
        result look partial.
        """
        if not self._supplements:
            return []
        sup_outcome = SearchOutcome(query=outcome.query, used_query=q, hits=[])
        extra = await self._fallback(
            q,
            k=k,
            freshness=freshness,
            domains=domains,
            exclude_domains=exclude_domains,
            outcome=sup_outcome,
            accept=accept,
            providers=self._supplements,
            soft_timeout=soft_timeout,
        )
        for name in sup_outcome.providers:
            if name not in outcome.providers:
                outcome.providers.append(name)
        if extra:
            outcome.warnings.append("supplement:" + ",".join(sup_outcome.providers))
        return extra

    async def _fuse(
        self,
        q: str,
        *,
        k: int,
        freshness,
        domains,
        exclude_domains,
        outcome: SearchOutcome,
        accept,
        providers,
        soft_timeout: float | None = None,
        pass_timeout: float | None = None,
        budget_class: str = "thorough",
    ) -> list[Hit]:
        # An explicit remaining wall clock is a hard cap. Without one, legacy
        # direct calls use the configured soft target; a budget class may only
        # tighten that target, never replace it with a fresh whole-request clock.
        hard_pass = soft_timeout is not None or pass_timeout is not None
        target = soft_timeout if soft_timeout is not None else self.s.fuse_soft_timeout_s
        if pass_timeout is not None:
            target = min(target, pass_timeout) if target > 0 else pass_timeout
        if target <= 0 and soft_timeout is not None:
            return []
        entry = time.monotonic()
        deadline = entry + target if target > 0 else None
        # The pass cap can be tighter than the request's own hard deadline
        # (fast = 0.9s pass cap inside a 1.2s deadline). In-flight providers are
        # allowed to run to the hard deadline; the shared loop below still stops
        # accepting a pending pool at the pass cap unless nothing usable arrived.
        hard_cap = entry + soft_timeout if soft_timeout is not None and soft_timeout > 0 else None

        async def one(p):
            name = getattr(p, "name", "?")
            p_start = time.perf_counter()
            timeout = self._provider_timeout(p)
            deadline_limited = False
            limit_at = hard_cap if hard_cap is not None else deadline
            if limit_at is not None and hard_pass:
                remaining = max(0.001, limit_at - time.monotonic())
                deadline_limited = remaining <= timeout
                timeout = min(timeout, remaining)
            inner = asyncio.ensure_future(
                p.search(  # type: ignore[attr-defined]
                    q,
                    k=max(k, 8),
                    freshness=freshness,
                    domains=domains,
                    exclude_domains=exclude_domains,
                )
            )
            try:
                raw = await asyncio.wait_for(inner, timeout=timeout)
                duration = (time.perf_counter() - p_start) * 1000
                METRICS.record_provider_timing(name, duration, status="ok")
                return name, accept(raw), None, duration
            except Exception as e:
                duration = (time.perf_counter() - p_start) * 1000
                if (
                    hard_pass
                    and deadline_limited
                    and isinstance(e, TimeoutError)
                    and deadline is not None
                    and inner.cancelled()
                ):
                    # ``wait_for`` cancels the inner task when its own timer
                    # fires. That is true even on Windows/Python 3.11 where the
                    # loop timer may fire a fraction of a millisecond before
                    # ``time.monotonic()`` reaches ``deadline``; checking the
                    # cancellation rather than the wall clock keeps a
                    # request-imposed cut from being recorded as a provider
                    # failure (which would poison the shared circuit breaker).
                    # A provider that raises TimeoutError on its own leaves
                    # ``inner`` finished, not cancelled, and still trips cooldown.
                    timed_out.add(asyncio.current_task())
                status = (
                    "timeout"
                    if isinstance(e, TimeoutError)
                    else str(e.code)
                    if isinstance(e, WebLensError)
                    else type(e).__name__
                )
                METRICS.record_provider_timing(name, duration, status=status)
                return name, [], e, duration

        if not providers:
            return []

        tasks = {asyncio.create_task(one(p)): getattr(p, "name", "?") for p in providers}
        pending: set = set(tasks)
        done: set = set()
        early = False
        timed_out: set = set()
        try:
            if deadline is None:
                done, pending = await asyncio.wait(tasks)
            else:
                rescue_used = False
                while pending:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if (
                            hard_pass
                            and not rescue_used
                            and hard_cap is not None
                            and deadline < hard_cap
                            and not self._accepted_from(done)
                        ):
                            # The soft pass cap cut an empty pool. The request
                            # still owns its hard deadline, so let the in-flight
                            # providers use it instead of failing while time
                            # remains. Once any usable hit is accepted the cap is
                            # honoured and the remainder is cut.
                            rescue_used = True
                            deadline = hard_cap
                            continue
                        break
                    finished, pending = await asyncio.wait(
                        pending,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    done |= finished
                    if not finished:
                        # The wait itself expired exactly at ``deadline``; let
                        # the deadline check at the top decide between rescue
                        # and cut.
                        continue
                    if self._early_pool_is_enough(self._accepted_from(done), k, budget_class=budget_class):
                        grace = (
                            min(
                                self.s.fuse_grace_s,
                                max(0.0, deadline - time.monotonic()),
                            )
                            if hard_pass
                            else self.s.fuse_grace_s
                        )
                        if grace > 0 and pending:
                            grace_done, pending = await asyncio.wait(pending, timeout=grace)
                            done |= grace_done
                        early = True
                        break
                if (
                    pending
                    and not early
                    and self._early_pool_is_enough(self._accepted_from(done), k, budget_class=budget_class)
                ):
                    early = True

                if early:
                    outcome.early_stopped = True
                    cancelled = sorted(tasks[task] for task in pending)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    done |= pending
                    pending = set()
                    if cancelled:
                        outcome.warnings.append("early_stop:" + ",".join(cancelled))
                elif hard_pass:
                    # A total budget is hard: no fresh clock for a thin pool.
                    # ``update`` rather than rebinding: ``one()`` records a
                    # deadline-limited inner timeout against the same set, and
                    # replacing it here would discard that already-finished cut.
                    timed_out.update(pending)
                    cancelled = sorted(tasks[task] for task in pending)
                    for task in timed_out:
                        task.cancel()
                    await asyncio.gather(*timed_out, return_exceptions=True)
                    done |= timed_out
                    pending = set()
                elif pending:
                    # Legacy direct calls retain their soft-timeout behavior:
                    # late providers may still contribute after the target.
                    more, pending = await asyncio.wait(pending)
                    done |= more

        finally:
            unfinished = [task for task in tasks if not task.done()]
            for task in unfinished:
                task.cancel()
            if unfinished:
                await asyncio.gather(*unfinished, return_exceptions=True)

        cut_tasks = set(timed_out)
        if hard_pass and deadline is not None and time.monotonic() >= deadline:
            # A final provider may return its timeout in the same completed set
            # as the successful provider, leaving no pending task to inspect.
            cut_tasks.update(
                task for task in done if not task.cancelled() and isinstance(task.result()[2], TimeoutError)
            )
        cut_names = {tasks[task] for task in cut_tasks}

        merged: list[Hit] = []
        # Walk completed tasks in the deterministic provider order, not over the
        # ``done`` set: set iteration depends on object identity, so merge order
        # (and therefore duplicate-keeping and score-tie order) varied from run
        # to run and from process to process.
        for task in tasks:
            if task not in done or task.cancelled():
                continue
            name, hits, err, _duration = task.result()
            if err is None:
                self._mark_success(name)
                outcome.providers.append(name)
                merged.extend(hits)
            else:
                # A deadline imposed by this request is not evidence that the
                # provider is unhealthy. Keep it visible to the caller without
                # poisoning the shared circuit breaker for later requests.
                if task not in cut_tasks:
                    self._mark_failure(name)
                outcome.failures[name] = (
                    "timeout"
                    if isinstance(err, TimeoutError)
                    else str(err.code)
                    if isinstance(err, WebLensError)
                    else type(err).__name__
                )
        for task in timed_out:
            name = tasks[task]
            outcome.failures[name] = "timeout"
        if cut_names:
            warning = "deadline_cut:" + ",".join(sorted(cut_names))
            if warning not in outcome.warnings:
                outcome.warnings.append(warning)
        return merged

    def _accepted_from(self, tasks) -> list[Hit]:
        hits: list[Hit] = []
        for task in tasks:
            if task.cancelled():
                continue
            _name, accepted, err, _duration = task.result()
            if err is None:
                hits.extend(accepted)
        return hits

    def _early_pool_is_enough(self, hits: list[Hit], k: int, *, budget_class: str = "thorough") -> bool:
        """Whether a deep, diverse pool permits cancelling slower providers.

        Only the measured Tavily pool may cancel slower providers. Generalized
        keyless early exit remains disabled until each latency class passes its
        relevance gate.
        """
        eligible = [h for h in hits if h.provider == "tavily"]
        urls = {h.url for h in eligible}
        if len(urls) < k + self.s.fuse_early_min_extra:
            return False
        # registrable_domain() expects a HOST, not the full URL.
        domains = {registrable_domain(host_of(h.url)) for h in eligible}
        return len(domains) >= self.s.fuse_early_min_domains
