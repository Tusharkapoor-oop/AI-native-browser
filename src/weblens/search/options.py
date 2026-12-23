"""Search options shared by the MCP tool surface and the provider router.

Tavily-style controls (``topic``, ``time_range``, ``start_date``/``end_date``)
have to be validated once and translated consistently, otherwise every provider
invents its own dialect and a caller cannot tell "no results" from "your filter
was silently dropped". This module is the single place that:

* parses and validates the caller's intent into a ``SearchOptions`` value,
* converts it into the per-provider ``freshness`` vocabulary that the keyless
  engines already understand,
* decides whether a candidate URL is inside the requested date window, so a
  provider that cannot filter server-side still cannot smuggle out-of-range
  documents into the result set.

Everything here is pure and synchronous, which keeps it trivially testable and
free of network I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from ..errors import ErrCode, WebLensError

Topic = Literal["general", "news", "finance"]

# Providers accept a coarse recency bucket; these are the values the router
# already understands. ``time_range`` maps onto them, and the exact window is
# enforced separately by ``SearchOptions.contains``.
FreshnessBucket = Literal["day", "week", "month", "year"]

ALLOWED_TOPICS: frozenset[str] = frozenset({"general", "news", "finance"})
ALLOWED_TIME_RANGES: frozenset[str] = frozenset({"day", "week", "month", "year", "any"})

# Tavily accepts both the long names and single letters; so do we.
_TIME_RANGE_ALIASES: dict[str, FreshnessBucket] = {
    "day": "day",
    "d": "day",
    "week": "week",
    "w": "week",
    "month": "month",
    "m": "month",
    "year": "year",
    "y": "year",
}

# A bucket is only a coarse hint for the provider; the precise window is what
# ``contains`` enforces. These are deliberately the same spans the bucket names
# imply so the two can never disagree.
_BUCKET_DAYS: dict[FreshnessBucket, int] = {
    "day": 1,
    "week": 7,
    "month": 30,
    "year": 365,
}

# Domains whose content is news rather than evergreen reference material. Used
# only to *prefer* these sources for topic=news; never to exclude others.
NEWS_HOST_MARKERS: frozenset[str] = frozenset(
    {
        "reuters.com",
        "apnews.com",
        "bbc.co.uk",
        "bbc.com",
        "nytimes.com",
        "theguardian.com",
        "washingtonpost.com",
        "bloomberg.com",
        "ft.com",
        "wsj.com",
        "cnbc.com",
        "aljazeera.com",
        "npr.org",
        "economist.com",
        "forbes.com",
        "techcrunch.com",
        "theverge.com",
        "arstechnica.com",
        "wired.com",
        "hindustantimes.com",
        "thehindu.com",
        "indianexpress.com",
        "timesofindia.indiatimes.com",
        "livemint.com",
        "moneycontrol.com",
        "thehindubusinessline.com",
        "business-standard.com",
        "ndtv.com",
        "cnn.com",
        "msnbc.com",
        "foxnews.com",
        "abcnews.go.com",
        "cbsnews.com",
        "nbcnews.com",
        "usatoday.com",
        "latimes.com",
        "news.ycombinator.com",
        "substack.com",
    }
)

# Hosts that serve exchange/regulator filings and market data. Only consulted
# when topic=finance, and only as a ranking preference.
FINANCE_HOST_MARKERS: frozenset[str] = frozenset(
    {
        "sec.gov",
        "nseindia.com",
        "bseindia.com",
        "rbi.org.in",
        "sebi.gov.in",
        "investor.gov",
        "finance.yahoo.com",
        "morningstar.com",
        "bloomberg.com",
        "reuters.com",
        "cnbc.com",
        "ft.com",
        "wsj.com",
        "marketwatch.com",
        "investopedia.com",
        "tradingview.com",
    }
)


def _parse_iso_date(value: str, *, name: str) -> date:
    """Parse ``YYYY-MM-DD`` strictly; reject anything else with a clear code."""
    text = value.strip()
    if len(text) != 10:
        raise WebLensError(
            f"{name} must be an ISO date (YYYY-MM-DD), got {value!r}",
            code=ErrCode.BAD_INPUT,
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise WebLensError(
            f"{name} must be a real calendar date (YYYY-MM-DD), got {value!r}",
            code=ErrCode.BAD_INPUT,
        ) from exc


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Validated, provider-agnostic description of a search request.

    ``start``/``end`` are inclusive calendar dates (UTC). ``bucket`` is the
    coarse recency hint forwarded to providers that can only filter coarsely.
    """

    topic: Topic = "general"
    bucket: FreshnessBucket | None = None
    start: date | None = None
    end: date | None = None
    # True when the caller supplied an explicit range; this is what makes the
    # post-filter mandatory even if the provider claimed to honour it.
    explicit_window: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    @classmethod
    def build(
        cls,
        *,
        topic: str | None = None,
        time_range: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        today: date | None = None,
    ) -> SearchOptions:
        """Validate the caller's controls and compute the effective window."""
        warnings: list[str] = []

        resolved_topic: Topic = "general"
        if topic is not None and str(topic).strip():
            candidate = str(topic).strip().lower()
            if candidate not in ALLOWED_TOPICS:
                raise WebLensError(
                    f"topic must be one of {sorted(ALLOWED_TOPICS)}, got {topic!r}",
                    code=ErrCode.BAD_INPUT,
                )
            resolved_topic = candidate  # type: ignore[assignment]

        bucket: FreshnessBucket | None = None
        if time_range is not None and str(time_range).strip().lower() != "any":
            key = str(time_range).strip().lower()
            if key not in _TIME_RANGE_ALIASES:
                raise WebLensError(
                    f"time_range must be day, week, month or year (d/w/m/y also accepted), got {time_range!r}",
                    code=ErrCode.BAD_INPUT,
                )
            bucket = _TIME_RANGE_ALIASES[key]

        start = _parse_iso_date(start_date, name="start_date") if start_date else None
        end = _parse_iso_date(end_date, name="end_date") if end_date else None

        if start and end and start > end:
            raise WebLensError(
                f"start_date ({start.isoformat()}) is after end_date ({end.isoformat()})",
                code=ErrCode.BAD_INPUT,
            )

        # A far-future bound is almost always a typo; it would silently return
        # nothing rather than tell the caller their filter is wrong.
        reference_day = today or datetime.now(UTC).date()
        for value, name in ((start, "start_date"), (end, "end_date")):
            if value is not None and value > reference_day + timedelta(days=1):
                raise WebLensError(
                    f"{name} ({value.isoformat()}) is in the future; dates must not exceed today",
                    code=ErrCode.BAD_INPUT,
                )

        explicit = bool(start or end)
        if bucket is not None and not explicit:
            # Derive the concrete window from the bucket so the post-filter and
            # the provider hint describe the same span.
            end = reference_day
            start = end - timedelta(days=_BUCKET_DAYS[bucket] - 1)
        elif bucket is not None and explicit:
            warnings.append("time_range_ignored_in_favour_of_explicit_dates")
            # The warning must be true: the explicit window replaces the coarse
            # bucket, so do not also forward ``freshness=week`` to providers and
            # narrow (or contradict) the caller's requested dates.
            bucket = None

        return cls(
            topic=resolved_topic,
            bucket=bucket,
            start=start,
            end=end,
            explicit_window=explicit or bucket is not None,
            warnings=tuple(warnings),
        )

    # ------------------------------------------------------------------ #
    # queries
    # ------------------------------------------------------------------ #
    @property
    def freshness(self) -> str | None:
        """The coarse bucket the provider APIs accept, if any."""
        return self.bucket

    @property
    def time_range(self) -> str | None:
        """Public echo of the bucket; returns 'any' when no window is set."""
        return self.bucket or "any"

    def contains(self, published: date | None) -> bool:
        """Is a document with this publication date inside the window?

        A document without a date is admitted only when the caller did **not**
        ask for an explicit window. Guessing "probably recent" is how stale
        results leak into a "last 24 hours" query, so undated documents are
        rejected once a window is in force.
        """
        if not self.explicit_window:
            return True
        if published is None:
            return False
        if self.start is not None and published < self.start:
            return False
        if self.end is not None and published > self.end:
            return False
        return True

    def supports_topic(self, provider: str) -> bool:
        """Whether the provider natively understands the requested topic."""
        if self.topic == "general":
            return True
        native_news = {"tavily", "brave", "searxng", "bing"}
        native_finance = {"tavily", "brave"}
        if self.topic == "news":
            return provider in native_news
        if self.topic == "finance":
            return provider in native_finance
        return True

    def provider_params(self, provider: str) -> dict[str, object]:
        """Native per-provider parameters for topic/time_range.

        Callers should still apply the client-side fallback in ``contains``
        because not every provider honours these knobs consistently.
        """
        params: dict[str, object] = {}
        if provider == "tavily":
            params["topic"] = self.topic
            if self.bucket is not None:
                params["time_range"] = self.bucket
        elif provider == "brave":
            # Brave has a news filter via result_filter=news, but the public web
            # endpoint used here is limited to freshness; map news/finance to
            # query hints handled by the router instead.
            if self.bucket is not None:
                params["freshness"] = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}[self.bucket]
        elif provider == "searxng":
            if self.bucket is not None:
                params["time_range"] = self.bucket
        elif provider == "bing":
            if self.bucket is not None:
                params["age_filter"] = {
                    "day": "+filterui:age-lt1440",
                    "week": "+filterui:age-lt10080",
                    "month": "+filterui:age-lt43200",
                    "year": "+filterui:age-lt525600",
                }[self.bucket]
        return params

    def summary(self) -> dict[str, object]:
        """Compact, JSON-safe echo of the effective options for tool output."""
        return {
            "topic": self.topic,
            "time_range": self.bucket,
            "start_date": self.start.isoformat() if self.start else None,
            "end_date": self.end.isoformat() if self.end else None,
        }


def parse_published_date(raw: str | None) -> date | None:
    """Best-effort date extraction from a provider-supplied string.

    Providers return RFC 1123 (``Tue, 05 Nov 2024 10:00:00 GMT``), ISO
    (``2024-11-05``, ``2024-11-05T10:00:00Z``) or a bare year-month. Returns
    ``None`` rather than guessing, so ``SearchOptions.contains`` can treat the
    document as undated.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    # ISO first: date or datetime, with or without a trailing Z.
    iso_candidate = text.replace("Z", "+00:00")
    try:
        if len(iso_candidate) == 10:
            return date.fromisoformat(iso_candidate)
        return datetime.fromisoformat(iso_candidate).date()
    except ValueError:
        pass

    # RFC 1123 / RFC 822 used by news feeds.
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    # Bare year-month, e.g. "2024-11".
    for fmt in ("%Y-%m", "%Y/%m/%d", "%d %b %Y", "%b %d, %Y"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.date().replace(day=1) if fmt == "%Y-%m" else parsed.date()
        except ValueError:
            continue

    # Last resort: a leading 4-digit year is enough to bound a "year" window.
    head = text[:4]
    if head.isdigit():
        try:
            return date(int(head), 1, 1)
        except ValueError:
            return None
    return None


def host_matches(host: str, markers: frozenset[str]) -> bool:
    """True when ``host`` equals or is a subdomain of one of ``markers``."""
    lowered = (host or "").lower().strip(".")
    return any(lowered == m or lowered.endswith("." + m) for m in markers)
