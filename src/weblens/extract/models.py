"""Pydantic models for content extraction.

These models are JSON-serializable and intentionally free of large runtime
imports so they can be built by extraction strategies, stored, and returned
without pulling in browser or parsing libraries.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class ContentScore(BaseModel):
    """Per-dimension extraction quality metrics and an aggregate score."""

    density: float = 0.0
    text_anchor_ratio: float = 0.0
    heading_coverage: float = 0.0
    paragraph_continuity: float = 0.0
    list_penalty: float = 0.0
    score: float = 0.0

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        data = super().model_dump(*args, **kwargs)
        data["score"] = self.score
        return data


class DocumentMetadata(BaseModel):
    """Normalized metadata for a source document."""

    url: str
    final_url: str = ""
    title: str = ""
    author: str | None = None
    published: str | None = None
    updated: str | None = None
    canonical_url: str | None = None
    site_name: str | None = None
    language: str | None = None
    reading_time: int | None = None
    fetched_at: str = ""
    sha256: str = ""
    kind: str = "html"
    page_type: str = "unknown"

    model_config = {"extra": "allow"}

    @model_validator(mode="after")
    def _default_final_url(self) -> DocumentMetadata:
        if not self.final_url:
            self.final_url = self.url
        return self

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def __contains__(self, key: str) -> bool:
        return hasattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def keys(self) -> list[str]:
        return ["title", "author", "published", "sitename"]


class DocumentSection(BaseModel):
    """A structural section inside a document."""

    level: int = Field(0, ge=0, le=6)
    heading: str | None = None
    content: str = ""
    start: int = 0
    end: int = 0


class ExtractedDocument(BaseModel):
    """Complete cleaned document with optional structural sections."""

    metadata: DocumentMetadata
    markdown: str = ""
    sections: list[DocumentSection] = Field(default_factory=list)
    links: list[tuple[str, str]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    needs_browser: bool = False
    truncated: bool = False

    @property
    def title(self) -> str:
        return self.metadata.title

    @property
    def text(self) -> str:
        return self.markdown


class ExtractedChunk(BaseModel):
    """A semantic chunk with provenance and token accounting."""

    idx: int = 0
    start: int = 0
    end: int = 0
    text: str = ""
    heading: str | None = None
    tokens: int = 0


class ExtractionStrategy(StrEnum):
    """Strategy used to extract content."""

    UNKNOWN = "unknown"
    FAST = "fast"
    READABILITY = "readability"
    BROWSER = "browser"


class ExtractionMetrics(BaseModel):
    """Observability metrics for one extraction attempt."""

    started_at: datetime = Field(default_factory=datetime.utcnow)
    elapsed_ms: int = 0
    tokens_input: int = 0
    tokens_output: int = 0
    strategies_attempted: list[ExtractionStrategy] = Field(default_factory=list)


class ExtractionResult(BaseModel):
    """Final output from an extraction pipeline."""

    status: str = "ok"
    document: ExtractedDocument | None = None
    chunks: list[ExtractedChunk] = Field(default_factory=list)
    quality: ContentScore = Field(default_factory=ContentScore)
    strategy_used: ExtractionStrategy = ExtractionStrategy.UNKNOWN
    strategies_attempted: list[ExtractionStrategy] = Field(default_factory=list)
    metrics: ExtractionMetrics = Field(default_factory=ExtractionMetrics)
    block_reason: str | None = None
    warnings: list[str] = Field(default_factory=list)
