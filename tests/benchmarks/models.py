"""Pydantic models for the WebLens quality benchmark fixtures."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ExtractedChunk(BaseModel):
    text: str
    span: tuple[int, int]
    heading: str | None = None


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str
    provider: str
    rank: int


class ResearchFinding(BaseModel):
    claim: str
    url: str
    span: list[int]
    heading: str | None = None


class ResearchReport(BaseModel):
    status: str
    findings: list[ResearchFinding]
    answer: str | None = None
    citations: list[str] = Field(default_factory=list)


class GroundTruthCase(BaseModel):
    case_id: str
    category: Literal["extraction", "search", "research"]
    query: str | None = None
    url: str | None = None
    expected_snippet: str | None = None
    expected_answer: str | None = None
    expected_hosts: list[str] = Field(default_factory=list)
    expected_sources: list[str] = Field(default_factory=list)
    expected_citations: list[str] = Field(default_factory=list)
    expected_status: str | None = None
    answerable: bool = True
    fixture_page: str | None = None


class BenchmarkResult(BaseModel):
    case_id: str
    category: str
    passed: bool
    metrics: dict[str, float | bool | str]
    details: str = ""


class FixturePage(BaseModel):
    filename: str
    url: str
    title: str
    keywords: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
