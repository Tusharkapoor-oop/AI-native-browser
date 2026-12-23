"""Shared Pydantic types for public API and MCP outputs.

These models mirror the compact JSON payloads historically returned by the
service. They provide runtime validation, autocomplete-friendly structure, and
a stable intermediate representation before serializing to JSON.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SearchResult(BaseModel):
    """One ranked search result."""

    model_config = ConfigDict(populate_by_name=True)

    title: str = Field(..., alias="t")
    url: str = Field(..., alias="u")
    snippet: str = Field(..., alias="s")
    date: str | None = Field(default=None, alias="d")
    provider: str | None = Field(default=None, alias="p")

    @field_validator("url")
    @classmethod
    def _url_required(cls, v: str) -> str:
        if not v:
            raise ValueError("url is required")
        return v


class SearchResponse(BaseModel):
    """Payload returned by the search service endpoint."""

    model_config = ConfigDict(populate_by_name=True)

    status: str
    query: str = Field(..., alias="q")
    n: int
    results: list[SearchResult] = Field(..., alias="res")
    elapsed_ms: int = Field(..., alias="ms")
    tokens: int = Field(..., alias="tok")
    providers: list[str] | None = Field(default=None, alias="prov")
    failures: dict[str, str] | None = Field(default=None, alias="fail")
    warnings: list[str] | None = Field(default=None, alias="warn")
    options: dict[str, Any] | None = Field(default=None, alias="opts")
    cut: bool | None = None
    metrics: dict[str, Any] | None = None


class Citation(BaseModel):
    """A single claim-level citation."""

    model_config = ConfigDict(populate_by_name=True)

    claim: str = Field(..., alias="c")
    url: str = Field(..., alias="u")
    fetched_at: str = Field(..., alias="at")
    span: list[int] = Field(..., alias="s")
    heading: str | None = Field(default=None, alias="h")
    published: str | None = Field(default=None, alias="d")
    confidence: float = 0.0

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp_confidence(cls, v: Any) -> Any:
        """Clamp confidence into [0, 1] instead of rejecting out-of-range input."""
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return v
        return min(1.0, max(0.0, float(v)))


class ResearchReport(BaseModel):
    """Deep-research output with evidence, citations and metadata."""

    model_config = ConfigDict(populate_by_name=True)

    status: str
    objective: str
    executive_summary: str
    key_findings: list[Citation]
    contradictions: list[dict]
    diversity_metrics: dict[str, Any]
    unresolved_gaps: list[str]
    warnings: list[str]
    bibliography: list[dict]
    methodology: dict[str, Any]
    metrics: dict[str, Any] | None = None


class DiversityMetrics(BaseModel):
    """Structured source-diversity metrics for a research result."""

    model_config = ConfigDict(populate_by_name=True)

    distinct_domains_count: int
    distinct_domains: list[str]
    primary_sources_count: int
    secondary_sources_count: int
    diversity_ratio: float
    tier_counts: dict[str, int] | None = None

    @field_validator("diversity_ratio", mode="before")
    @classmethod
    def _clamp_ratio(cls, v: Any) -> Any:
        """Clamp the ratio into [0, 1] instead of rejecting out-of-range input."""
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return v  # let pydantic surface a proper type error
        return min(1.0, max(0.0, float(v)))


class Methodology(BaseModel):
    """Methodological metadata for a research run."""

    model_config = ConfigDict(populate_by_name=True)

    subqueries_searched: list[str]
    pages_examined: int
    elapsed_ms: int
    tokens_returned: int
    iterations: int | None = Field(default=None)
    stop_reason: str | None = Field(default=None)
