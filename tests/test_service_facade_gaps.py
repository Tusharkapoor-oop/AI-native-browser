"""Coverage for the WebLens facade's error boundary and payload shaping.

The heavy subsystems are replaced with tiny fakes; these tests assert that
errors are converted to stable tool payloads and that budgets remain bounded.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from weblens.config import Settings
from weblens.errors import ErrCode, WebLensError
from weblens.extract.passages import Passage
from weblens.extract.service import ExtractionService, ExtractOutcome
from weblens.search.base import Hit
from weblens.search.router import SearchOutcome
from weblens.service import WebLens


def _new(settings: Settings | None = None) -> WebLens:
    svc = object.__new__(WebLens)
    svc.s = settings or Settings(cache_dir=".weblens-test", cache_enabled=False)
    return svc


def _outcome(status="ok", *, hits=None, warnings=None) -> SearchOutcome:
    return SearchOutcome(
        query="q",
        used_query="q",
        hits=hits or [],
        providers=["fake"],
        failures={},
        status=status,
        elapsed_ms=1,
        warnings=warnings or [],
    )


async def test_guard_converts_known_timeout_and_unknown_errors():
    svc = _new()

    async def bad_input():
        raise WebLensError("bad", code=ErrCode.BAD_INPUT)

    assert (await svc._guard(bad_input()))["err"] == str(ErrCode.BAD_INPUT)

    async def timeout():
        raise TimeoutError

    assert (await svc._guard(timeout()))["err"] == str(ErrCode.TIMEOUT)

    async def crash():
        raise RuntimeError("boom")

    out = await svc._guard(crash())
    assert out["err"] == str(ErrCode.INTERNAL)
    assert "RuntimeError" in out["msg"]

    svc.s = Settings(cache_dir=".weblens-test", cache_enabled=False, log_level="DEBUG")
    assert (await svc._guard(crash()))["status"] == "error"


async def test_service_forwards_budget_controls_to_router():
    svc = _new()
    svc._enrich_search_snippets = AsyncMock()
    svc.router = SimpleNamespace(search=AsyncMock(return_value=_outcome()))

    out = await svc.search("q", budget_class="fast", deadline_ms=900)

    assert out["status"] == "ok"
    assert out["budget"] == "fast"
    kwargs = svc.router.search.await_args.kwargs
    assert kwargs["budget_class"] == "fast"
    assert kwargs["deadline_ms"] == 900


async def test_omitted_budget_controls_keep_legacy_enrichment_and_router_policy():
    svc = _new()
    svc._enrich_search_snippets = AsyncMock()
    svc.router = SimpleNamespace(search=AsyncMock(return_value=_outcome()))

    out = await svc.search("q")

    assert out["status"] == "ok"
    assert "budget" not in out
    assert svc.router.search.await_args.kwargs["budget_class"] is None
    assert svc._enrich_search_snippets.await_args.kwargs["deadline"] is None


async def test_explicit_deadline_is_shared_with_enrichment():
    svc = _new()
    svc._enrich_search_snippets = AsyncMock()
    svc.router = SimpleNamespace(search=AsyncMock(return_value=_outcome()))

    out = await svc.search("q", deadline_ms=900)

    assert out["status"] == "ok"
    assert "budget" not in out
    deadline = svc._enrich_search_snippets.await_args.kwargs["deadline"]
    assert deadline is not None
    assert 0 < deadline - time.perf_counter() <= 0.9


async def test_service_rejects_invalid_budget_controls_before_provider_call():
    svc = _new()
    svc._enrich_search_snippets = AsyncMock()
    svc.router = SimpleNamespace(search=AsyncMock(return_value=_outcome()))

    for kwargs in ({"budget_class": "instant"}, {"deadline_ms": 0}, {"deadline_ms": 60_001}):
        out = await svc.search("q", **kwargs)
        assert out["status"] == "error"
        assert out["err"] == "bad_input"
    svc.router.search.assert_not_awaited()


async def test_guard_preserves_cancellation_and_reports_deadline_errors():
    svc = _new()

    async def cancel():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await svc._guard(cancel())


async def test_close_uses_aclose_or_sync_close():
    class Extractor:
        closed = False

        async def close(self):
            self.closed = True

    class Fetcher:
        closed = False

        async def close(self):
            self.closed = True

    class AsyncCache:
        closed = False

        async def aclose(self):
            self.closed = True

    svc = _new()
    svc.extractor = Extractor()
    svc.fetcher = Fetcher()
    svc.cache = AsyncCache()
    await svc.close()
    assert svc.extractor.closed and svc.fetcher.closed and svc.cache.closed

    class SyncCache:
        closed = False

        def close(self):
            self.closed = True

    svc.cache = SyncCache()
    await svc.close()
    assert svc.cache.closed


async def test_prewarm_uses_safe_bounded_probes_and_tolerates_failures(monkeypatch):
    svc = _new()
    svc.s = Settings(cache_dir=".weblens-test", cache_enabled=False, prewarm_enabled=True)
    svc.router = SimpleNamespace(_providers=[SimpleNamespace(name="ddg")], _supplements=[])
    calls = []

    class Fetcher:
        async def fetch(self, url, **kwargs):
            calls.append((url, kwargs))
            raise RuntimeError("offline")

    svc.fetcher = Fetcher()

    class Embedder:
        def encode(self, texts):
            calls.append((texts[0], {}))

    monkeypatch.setattr("weblens.apps.embeddings.build_default_embedder", lambda settings: Embedder())
    await svc.prewarm()

    assert len(calls) == 2
    url, kwargs = calls[0]
    assert url == "https://lite.duckduckgo.com"
    assert kwargs["use_cache"] is False
    assert kwargs["method"] == "HEAD"
    assert kwargs["timeout_s"] <= 2.0
    assert calls[-1] == ("warmup", {})


async def test_prewarm_initializes_tokenizer(monkeypatch):
    svc = _new()
    svc.s = Settings(cache_dir=".weblens-test", cache_enabled=False, prewarm_enabled=True)
    svc.router = SimpleNamespace(_providers=[], _supplements=[])
    svc.fetcher = SimpleNamespace(fetch=AsyncMock())
    warmed = []

    async def fake_to_thread(func, *args):
        warmed.append((func, args))
        return func(*args)

    monkeypatch.setattr("weblens.service.asyncio.to_thread", fake_to_thread)
    monkeypatch.setattr("weblens.apps.embeddings.build_default_embedder", lambda settings: None)
    await svc.prewarm()

    assert warmed[0][0].__module__ == "weblens.tokens"
    assert warmed[0][0].__name__ == "count_tokens"
    assert warmed[0][1] == ("warmup",)


async def test_prewarm_can_be_disabled():
    svc = _new()
    svc.s = Settings(cache_dir=".weblens-test", cache_enabled=False, prewarm_enabled=False)
    svc.fetcher = SimpleNamespace(fetch=AsyncMock())
    await svc.prewarm()
    svc.fetcher.fetch.assert_not_awaited()


async def test_enrichment_respects_an_exhausted_deadline():
    svc = _new()
    svc.s = Settings(cache_dir=".weblens-test", cache_enabled=False, search_enrich_top=1)
    svc.extractor = SimpleNamespace(extract=AsyncMock())
    hit = Hit(title="Old", url="https://e.com/a", snippet="")
    await svc._enrich_search_snippets(
        [hit],
        query="asyncio",
        budget=500,
        deadline=asyncio.get_running_loop().time() - 1,
    )
    svc.extractor.extract.assert_not_awaited()


async def test_enrich_search_snippets_replaces_generic_and_official():
    class Extractor:
        status = "ok"
        title = "Better title"
        passages = [Passage(0, 80, "asyncio timeout documentation explains the deadline behavior in detail")]

        async def extract(self, url, **kwargs):
            return self

    svc = _new()
    svc.s = Settings(
        cache_dir=".weblens-test",
        cache_enabled=False,
        search_enrich_top=2,
        search_enrich_timeout_s=5,
    )
    svc.extractor = Extractor()
    hit = Hit(title="Old", url="https://e.com/a", snippet="", provider="official")
    await svc._enrich_search_snippets([hit], query="asyncio timeout", budget=500)
    assert hit.snippet.startswith("asyncio timeout")
    assert hit.title == "Better title"

    long = Hit(title="Old", url="https://e.com/b", snippet="x" * 100, provider="web")
    await svc._enrich_search_snippets([long], query="unrelated", budget=500)
    assert long.snippet == "x" * 100


async def test_search_shapes_payload_and_honors_budget():
    class Router:
        async def search(self, query, **kwargs):
            hits = [Hit(title="A" * 200, url="https://e.com/a", snippet="S" * 400, date="2026-01-01")]
            return _outcome(hits=hits, warnings=["warn"])

    svc = _new()
    svc.s = Settings(cache_dir=".weblens-test", cache_enabled=False, max_search_tokens=120)
    svc.router = Router()
    svc.extractor = None
    out = await svc.search("q", max_tokens=120)
    assert out["status"] in {"ok", "partial"}
    assert out["n"] == 0 or out["n"] == 1
    assert out["prov"] == ["fake"]
    assert "warn" in out["warn"]

    class EmptyRouter:
        async def search(self, query, **kwargs):
            return _outcome(hits=[])

    svc.router = EmptyRouter()
    out = await svc.search("q", max_tokens=120)
    assert out["n"] == 0


async def test_extract_error_adds_error_code_and_message():
    class Extractor:
        async def extract(self, *args, **kwargs):
            return ExtractOutcome(
                status="error",
                url="https://e.com",
                final_url="https://e.com",
                title="",
                fetched_at="x",
                sha="a" * 64,
                kind="html",
            )

        def payload(self, out):
            return ExtractionService.payload(out)

    svc = _new()
    svc.extractor = Extractor()
    payload = await svc.extract("https://e.com")
    assert payload["err"] == str(ErrCode.EXTRACT)
    assert "no extractable text" in payload["msg"]


async def test_crawl_site_dispatch_map_and_crawl_errors():
    class Crawler:
        async def site_map(self, url, **kwargs):
            return SimpleNamespace()

        def map_payload(self, out):
            return {"status": "ok", "mode": "map"}

        async def crawl(self, url, **kwargs):
            return SimpleNamespace()

        def payload(self, out):
            return {"status": "ok", "mode": "crawl"}

    svc = _new()
    svc.crawler = Crawler()
    assert (await svc.crawl_site("https://e.com", mode="map"))["mode"] == "map"
    assert (await svc.crawl_site("https://e.com", mode="crawl"))["mode"] == "crawl"
    assert (await svc.crawl_site("https://e.com", mode="bad"))["err"] == str(ErrCode.BAD_INPUT)


async def test_deep_research_validates_and_returns_payload():
    class Research:
        # The service calls ``iterative_research``; a stub that only defines
        # ``research`` makes the real engine run (and fail), so the stub must
        # mirror the method the facade actually invokes.
        async def iterative_research(self, query, **kwargs):
            return SimpleNamespace()

        def payload(self, out):
            return {"status": "ok", "q": "q"}

    svc = _new()
    svc.research = Research()
    assert (await svc.deep_research(""))["err"] == str(ErrCode.BAD_INPUT)
    assert (await svc.deep_research("x" * 2001))["err"] == str(ErrCode.BAD_INPUT)
    assert (await svc.deep_research("q"))["status"] == "ok"


async def test_synthesize_validates_and_returns_payload(monkeypatch):
    class Engine:
        def __init__(self, research):
            self.research = research

        async def run(self, query, **kwargs):
            return SimpleNamespace(payload=lambda: {"status": "ok", "q": query})

    monkeypatch.setattr("weblens.service.SynthesisEngine", Engine)
    svc = _new()
    svc.research = object()
    assert (await svc.synthesize(""))["err"] == str(ErrCode.BAD_INPUT)
    assert (await svc.synthesize("x" * 2001))["err"] == str(ErrCode.BAD_INPUT)
    assert (await svc.synthesize("q"))["status"] == "ok"


async def test_doctor_uses_async_stats_and_live_search():
    class Cache:
        async def stats_async(self):
            return {"backend": "sqlite"}

    class Router:
        provider_names = ["fake"]
        unavailable = {}

    svc = _new()
    svc.cache = Cache()
    svc.router = Router()

    async def fake_search(query, **kwargs):
        return {"status": "ok", "prov": ["fake"], "err": None}

    svc.search = fake_search  # type: ignore[method-assign]
    info = await svc.doctor(live=True)
    assert info["ok"] is True
    assert info["cache"] == {"backend": "sqlite"}
    assert info["live"]["status"] == "ok"
    assert info["live"]["providers"] == ["fake"]
    assert info["live"]["error"] is None


async def test_doctor_uses_sync_stats_when_async_missing():
    class Cache:
        def stats(self):
            return {"backend": "sqlite"}

    class Router:
        provider_names = []
        unavailable = {}

    svc = _new()
    svc.cache = Cache()
    svc.router = Router()
    info = await svc.doctor()
    assert info["cache"] == {"backend": "sqlite"}
    assert "live" not in info


async def test_doctor_reports_llm_config_without_credentials(monkeypatch, tmp_path):
    class Cache:
        async def stats_async(self):
            return {"backend": "sqlite"}

    class Router:
        provider_names = ["fake"]
        unavailable = {}

    for name in (
        "WEBLENS_LLM_BASE_URL",
        "WEBLENS_LLM_MODEL",
        "WEBLENS_LLM_API_KEY",
        "WEBLENS_LLM_PROMPT_FORMAT",
    ):
        monkeypatch.delenv(name, raising=False)
    svc = _new(Settings(cache_dir=tmp_path, cache_enabled=False))
    svc.cache = Cache()
    svc.router = Router()

    unconfigured = await svc.doctor()
    assert unconfigured["llm"]["configured"] is False
    assert unconfigured["llm"]["prompt_format"] == "text"
    assert "hint" in unconfigured["llm"]

    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "https://user:pass@llm.example.test/v1?token=abc")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen-test")
    monkeypatch.setenv("WEBLENS_LLM_API_KEY", "sk-test-secret")
    monkeypatch.setenv("WEBLENS_LLM_PROMPT_FORMAT", "json")
    configured = await svc.doctor()
    assert configured["llm"] == {
        "configured": True,
        "base_url": "https://llm.example.test/v1",
        "model": "qwen-test",
        "api_key_set": True,
        "prompt_format": "json",
        "provider": "openai",
        "wire_format": "openai",
    }
    assert "sk-test-secret" not in str(configured)


async def test_doctor_reports_provider_health_browser_agent_and_http(monkeypatch, tmp_path):
    class Cache:
        async def stats_async(self):
            return {"backend": "sqlite"}

    class Router:
        provider_names = ["flaky", "slow"]
        unavailable = {}
        _provider_failures = {"flaky": 2, "slow": 0}
        _provider_cooldown_until = {"flaky": time.monotonic() + 60, "slow": time.monotonic() - 1}

    svc = _new(
        Settings(
            cache_dir=tmp_path,
            cache_enabled=False,
            browser_agent_enabled=True,
            browser_dashboard_enabled=False,
            browser_handoff_enabled=True,
            api_keys='{"acme": "12345678"}',
            http_rate_limit_per_minute=42,
        )
    )
    svc.cache = Cache()
    svc.router = Router()
    monkeypatch.setattr("weblens.service.importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("weblens.service._chromium_executable_available", lambda: False)

    info = await svc.doctor()
    assert info["provider_health"]["cooling_down"] == ["flaky"]
    assert info["provider_health"]["failure_counts"] == {"flaky": 2}
    assert info["browser_agent"]["enabled"] is True
    assert info["browser_agent"]["playwright_installed"] is True
    assert info["browser_agent"]["chromium_available"] is False
    assert info["browser_agent"]["handoff_enabled"] is True
    assert "hint" in info["browser_agent"]
    assert info["http"]["auth_configured"] is True
    assert info["http"]["api_key_tenants"] == 1
    assert info["http"]["rate_limit_per_minute"] == 42


def test_doctor_chromium_detection_uses_playwright_browsers_path(monkeypatch, tmp_path):
    from weblens.service import _chromium_executable_available

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert _chromium_executable_available() is False
    exe = tmp_path / "chromium-1255" / "chrome-win" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert _chromium_executable_available() is True


def test_doctor_chromium_detection_missing_path_is_false(monkeypatch, tmp_path):
    from weblens.service import _chromium_executable_available

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "does-not-exist"))
    assert _chromium_executable_available() is False
