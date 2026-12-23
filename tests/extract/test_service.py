from __future__ import annotations

import pytest

from weblens.config import Settings
from weblens.extract.html import ExtractedDoc
from weblens.extract.service import ExtractionService


@pytest.fixture
def minimal_service(tmp_path):
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        allow_browser=False,
        search_providers="ddg",
    )
    from weblens.cache import Cache
    from weblens.net import SafeFetcher

    svc = ExtractionService(settings, SafeFetcher(settings), Cache(settings))
    return svc


def _service_with_doc(settings, doc: ExtractedDoc) -> ExtractionService:
    svc = object.__new__(ExtractionService)
    svc.s = settings
    svc._renderer = None

    async def fake_fetch_doc(url, **kwargs):
        return doc

    svc.fetch_doc = fake_fetch_doc  # type: ignore[method-assign]
    return svc


async def test_short_page_with_no_query_overlap_returns_verbatim_text(settings):
    text = "This domain is for use in documentation examples without needing permission."
    doc = ExtractedDoc(
        url="https://example.com/",
        final_url="https://example.com/",
        title="Example Domain",
        text=text,
        fetched_at="2026-11-05T00:00:00Z",
        sha256="a" * 64,
    )
    out = await _service_with_doc(settings, doc).extract(
        "https://example.com/", query="what is this page?"
    )
    assert out.status == "partial"
    assert out.passages
    assert "documentation examples" in out.passages[0].text
    assert "short_page_fallback" in out.warnings
    assert "no_query_match" not in out.warnings


async def test_long_page_with_no_query_overlap_stays_no_reliable_result(settings):
    text = "Colors and music only. " * 400
    doc = ExtractedDoc(
        url="https://example.com/long",
        final_url="https://example.com/long",
        title="Long unrelated page",
        text=text,
        fetched_at="2026-11-05T00:00:00Z",
        sha256="a" * 64,
    )
    out = await _service_with_doc(settings, doc).extract(
        "https://example.com/long", query="asyncio timeout"
    )
    assert out.status == "no_reliable_result"
    assert out.passages == []
    assert "no_query_match" in out.warnings


async def test_extract_payload_spans_point_to_returned_cited_text(settings):
    text = (
        "The first sentence is a decoy.\n\n"
        "asyncio.timeout() returns an asynchronous context manager. "
        "When the deadline expires it cancels the current task."
    )
    doc = ExtractedDoc(
        url="https://example.com/asyncio",
        final_url="https://example.com/asyncio",
        title="Timeouts",
        text=text,
        fetched_at="2026-11-05T00:00:00Z",
        sha256="b" * 64,
    )
    out = await _service_with_doc(settings, doc).extract(
        "https://example.com/asyncio", query="asyncio timeout"
    )
    assert out.status in {"ok", "partial"}
    assert out.passages
    payload = ExtractionService.payload(out)
    for p in payload["ps"]:
        assert p["x"] == text[p["s"][0] : p["s"][1]]


async def test_service_extracts_without_browser(settings):
    text = "One clear paragraph of content with enough length to be retained after chunking."
    doc = ExtractedDoc(
        url="https://example.com/",
        final_url="https://example.com/",
        title="Sample",
        text=text * 5,
        fetched_at="2026-11-05T00:00:00Z",
        sha256="c" * 64,
    )
    out = await _service_with_doc(settings, doc).extract("https://example.com/")
    assert out.status == "ok"
    assert out.passages
