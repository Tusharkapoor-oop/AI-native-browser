"""Service-level tests for the Tavily-parity search controls.

The router tests prove the window is enforced; these prove the *service* surface
behaves: validation errors reach the caller as bad_input, the effective options
are echoed so an empty page is distinguishable from a filtered one, and the
raw-content switch is wired to the extraction path.
"""

from __future__ import annotations

import pytest

from weblens.config import Settings
from weblens.search.base import Hit
from weblens.service import WebLens


class _Provider:
    name = "fake"

    def __init__(self, hits: list[Hit]):
        self.hits = hits

    async def search(self, query: str, **kwargs):
        return list(self.hits)


def _service(tmp_path, hits: list[Hit] | None = None) -> WebLens:
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        search_providers="ddg",
        supplement_providers="",
        auto_include_tavily=False,
        tavily_api_key=None,
    )
    svc = WebLens(settings)
    if hits is not None:
        svc.router._providers = [_Provider(hits)]  # type: ignore[assignment]
    return svc


def _hit(title: str, url: str, when: str | None = None) -> Hit:
    return Hit(title=title, url=url, snippet=f"kubernetes ingress {title}", date=when, provider="fake")


@pytest.mark.asyncio
async def test_search_reports_a_malformed_start_date_as_bad_input(tmp_path):
    """Bad dates must come back as the standard error payload, not an exception.

    Every service method is wrapped in ``_guard``, which converts WebLensError
    into ``{"status": "error", "err": "bad_input"}``. Validation therefore has to
    run inside that wrapper, or the same mistake produces two different response
    shapes depending on which parameter it was.
    """
    svc = _service(tmp_path)
    try:
        out = await svc.search("kubernetes ingress", start_date="11/11/2026")
        assert out["status"] == "error"
        assert out["err"] == "bad_input"
        assert "start_date" in out["msg"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_search_rejects_start_after_end(tmp_path):
    svc = _service(tmp_path)
    try:
        out = await svc.search("q", start_date="2026-06-01", end_date="2026-01-01")
        assert out["status"] == "error"
        assert out["err"] == "bad_input"
        assert "after end_date" in out["msg"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_search_rejects_an_unknown_topic(tmp_path):
    svc = _service(tmp_path)
    try:
        out = await svc.search("q", topic="sports")
        assert out["status"] == "error"
        assert out["err"] == "bad_input"
        assert "topic" in out["msg"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_effective_options_are_echoed_when_a_window_is_set(tmp_path):
    """A filtered-but-empty answer must be distinguishable from a real empty one."""
    svc = _service(tmp_path, [_hit("stale", "https://a.example.com/x", "2020-01-01")])
    try:
        out = await svc.search(
            "kubernetes ingress", start_date="2026-11-01", end_date="2026-11-11"
        )
        assert "opts" in out, "the effective window must be reported"
        assert out["opts"]["start_date"] == "2026-11-01"
        assert out["opts"]["end_date"] == "2026-11-11"
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_topic_is_echoed_even_without_a_window(tmp_path):
    svc = _service(tmp_path, [_hit("recent", "https://a.example.com/y", "2026-11-10")])
    try:
        out = await svc.search("kubernetes ingress", topic="news")
        assert out["opts"]["topic"] == "news"
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_plain_search_omits_opts_to_save_tokens(tmp_path):
    """No window and no topic means nothing worth echoing."""
    svc = _service(tmp_path, [_hit("recent", "https://a.example.com/z", "2026-11-10")])
    try:
        out = await svc.search("kubernetes ingress")
        assert "opts" not in out
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_time_range_is_accepted_and_echoed(tmp_path):
    svc = _service(tmp_path, [_hit("recent", "https://a.example.com/t", "2026-11-10")])
    try:
        out = await svc.search("kubernetes ingress", time_range="week")
        assert out["opts"]["time_range"] == "week"
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["decade", "hour", "fortnight"])
async def test_unknown_time_range_is_rejected(tmp_path, bad):
    svc = _service(tmp_path)
    try:
        out = await svc.search("q", time_range=bad)
        assert out["status"] == "error"
        assert out["err"] == "bad_input"
        assert "time_range" in out["msg"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_include_raw_content_rejects_an_unknown_format(tmp_path):
    svc = _service(tmp_path)
    try:
        out = await svc.extract(
            "https://example.com", include_raw_content=True, raw_format="html"
        )
        assert out["status"] == "error"
        assert out["err"] == "bad_input"
        assert "raw_format" in out["msg"]
    finally:
        await svc.close()
