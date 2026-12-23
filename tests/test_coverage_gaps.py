"""Offline coverage for smaller gaps across metrics, net and browser helpers.

Everything here is deterministic: fake curl_cffi / prometheus_client modules
are injected through ``sys.modules``, proxy health checks use a fake
``httpx.AsyncClient``, and journals write only under ``tmp_path``.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from weblens.agent_browser.snapshot import build_snapshot
from weblens.browser import journal as journal_module
from weblens.browser.journal import TaskJournal
from weblens.browser.redaction import is_secret_autocomplete, is_secret_element, redact_values
from weblens.config import Settings
from weblens.errors import FetchError
from weblens.metrics import METRICS, MetricsCollector, _try_attach_prometheus
from weblens.net import captcha as captcha_module
from weblens.net import fingerprint as fingerprint_module
from weblens.net import proxy as proxy_module
from weblens.net.captcha import BotBlockDetector, SolverRegistry
from weblens.net.fingerprint import _CurlCffiTransport, impersonate_transport
from weblens.net.proxy import ProxyChain, ProxyDescriptor


def _settings(tmp_path: Any, **kwargs: Any) -> Settings:
    defaults: dict[str, Any] = {
        "cache_dir": tmp_path / "cache",
        "cache_enabled": False,
        "allow_browser": False,
        "search_providers": "ddg",
    }
    defaults.update(kwargs)
    return Settings(**defaults)


# --- metrics -------------------------------------------------------------------


def test_metrics_disabled_paths_extra_and_research_defaults():
    disabled = MetricsCollector(enabled=False)
    disabled.record_provider_timing("tavily", 10.0)
    disabled.record_research_iteration(3)
    disabled.record_research_search(4)
    disabled.record_tool_timing("tool", 5.0, status="error")
    disabled.set("ignored", "value")
    assert disabled.as_dict() == {"enabled": False}
    assert disabled.prometheus() == ""

    enabled = MetricsCollector(enabled=True)
    enabled.set("build", {"commit": "abc"})
    enabled.record_research_iteration()
    enabled.record_research_search()
    data = enabled.as_dict()
    assert data["extra"] == {"build": {"commit": "abc"}}
    assert data["research"] == {"iterations": 1, "searches": 1}
    text = enabled.prometheus()
    assert "weblens_research_iterations_total 1" in text
    assert "weblens_research_searches_total 1" in text
    assert "_total_total" not in text


def test_metrics_time_provider_is_a_context_manager():
    metrics = MetricsCollector(enabled=True)
    with metrics.time_provider("tavily"):
        pass
    provider = metrics.as_dict()["providers"]["tavily"]
    assert provider["duration_ms"]["count"] == 1
    assert provider["failures"] == 0

    with pytest.raises(RuntimeError), metrics.time_provider("tavily", status="timeout"):
        raise RuntimeError("boom")
    data = metrics.as_dict()["providers"]["tavily"]
    assert data["duration_ms"]["count"] == 2
    assert data["failures"] == 1

    # Decorator usage also works through ContextDecorator.
    @metrics.time_provider("decorated")
    def _work() -> int:
        return 7

    assert _work() == 7
    assert metrics.as_dict()["providers"]["decorated"]["duration_ms"]["count"] == 1


def test_try_attach_prometheus_mirrors_timings_into_fake_registry(monkeypatch):
    created: list[tuple[str, Any]] = []

    class FakeRegistry:
        pass

    class FakeHistogram:
        def __init__(self, name: str, description: str, labels: list[str], registry: Any = None) -> None:
            self.name = name
            self.description = description
            self.labels_arg = labels
            self.registry = registry
            self.label_kwargs: dict[str, str] | None = None
            self.values: list[float] = []
            created.append(("histogram", self))

        def labels(self, **kwargs: str) -> FakeHistogram:
            self.label_kwargs = kwargs
            return self

        def observe(self, value: float) -> None:
            if value < 0:
                raise RuntimeError("negative observation rejected")
            self.values.append(value)

    class FakeCounter:
        def __init__(self, name: str, description: str, labels: list[str], registry: Any = None) -> None:
            self.name = name
            self.description = description
            self.labels_arg = labels
            self.registry = registry
            self.label_kwargs: dict[str, str] | None = None
            self.increments = 0
            created.append(("counter", self))

        def labels(self, **kwargs: str) -> FakeCounter:
            self.label_kwargs = kwargs
            return self

        def inc(self) -> None:
            self.increments += 1

    module = types.ModuleType("prometheus_client")
    module.CollectorRegistry = FakeRegistry  # type: ignore[attr-defined]
    module.Counter = FakeCounter  # type: ignore[attr-defined]
    module.Histogram = FakeHistogram  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "prometheus_client", module)

    original = METRICS.record_provider_timing
    try:
        _try_attach_prometheus()
        assert METRICS.record_provider_timing is not original
        METRICS.record_provider_timing("fake-provider", 1500.0)
        METRICS.record_provider_timing("fake-provider", 25.0, status="timeout")
        # A failure inside the mirrored registry is swallowed.
        METRICS.record_provider_timing("fake-provider", -1.0)
    finally:
        METRICS.__dict__.pop("record_provider_timing", None)
        METRICS._provider_histogram.pop("fake-provider", None)
        METRICS._provider_failures.pop("fake-provider", None)

    histograms = [obj for kind, obj in created if kind == "histogram"]
    counters = [obj for kind, obj in created if kind == "counter"]
    assert len(histograms) == 1
    assert len(counters) == 1
    histogram = histograms[0]
    assert histogram.name == "weblens_provider_request_duration_ms"
    assert histogram.labels_arg == ["provider"]
    assert isinstance(histogram.registry, FakeRegistry)
    assert histogram.label_kwargs == {"provider": "fake-provider"}
    assert histogram.values == [1500.0, 25.0]
    counter = counters[0]
    assert counter.name == "weblens_provider_failures_total"
    assert isinstance(counter.registry, FakeRegistry)
    assert counter.label_kwargs == {"provider": "fake-provider"}
    assert counter.increments == 1


# --- fingerprint ----------------------------------------------------------------


class _FakeCurlResult:
    def __init__(
        self,
        status_code: int = 201,
        headers: dict[str, str] | None = None,
        body: bytes = b"ok",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.body = body

    async def aread(self) -> bytes:
        return self.body


class _FakeCurlSession:
    created: list[_FakeCurlSession] = []
    request_error: Exception | None = None
    result: _FakeCurlResult = _FakeCurlResult()

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.requests: list[dict[str, Any]] = []
        type(self).created.append(self)

    async def __aenter__(self) -> _FakeCurlSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    async def request(self, **kwargs: Any) -> _FakeCurlResult:
        self.requests.append(kwargs)
        if type(self).request_error is not None:
            raise type(self).request_error
        return type(self).result


def _install_fake_curl_cffi(monkeypatch: pytest.MonkeyPatch) -> None:
    requests_module = types.ModuleType("curl_cffi.requests")
    requests_module.AsyncSession = _FakeCurlSession  # type: ignore[attr-defined]
    package = types.ModuleType("curl_cffi")
    package.requests = requests_module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "curl_cffi", package)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", requests_module)


def test_impersonate_transport_falls_back_without_curl_cffi(monkeypatch):
    monkeypatch.setitem(sys.modules, "curl_cffi", None)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", None)
    transport = impersonate_transport(proxy="http://proxy.example:8080", verify=False, http2=False)
    assert type(transport) is httpx.AsyncHTTPTransport


def test_impersonate_transport_wraps_construction_failure(monkeypatch):
    _install_fake_curl_cffi(monkeypatch)

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("cannot wrap transport")

    monkeypatch.setattr(fingerprint_module, "_CurlCffiTransport", explode)
    with pytest.raises(FetchError, match="failed to create impersonation transport: cannot wrap transport") as info:
        impersonate_transport()
    assert info.value.retryable is False


async def test_curl_cffi_transport_round_trip_and_proxy_copy(monkeypatch):
    _install_fake_curl_cffi(monkeypatch)
    monkeypatch.setattr(_FakeCurlSession, "request_error", None)
    monkeypatch.setattr(_FakeCurlSession, "result", _FakeCurlResult(201, {"x-answer": "42"}, b"ok"))
    _FakeCurlSession.created.clear()

    transport = impersonate_transport(
        proxy="http://proxy.example:8080",
        verify=False,
        http2=False,
        impersonate="chrome-test",
    )
    assert isinstance(transport, _CurlCffiTransport)
    assert transport.safe_kwargs() == {
        "proxy": "http://proxy.example:8080",
        "verify": False,
        "http2": False,
        "impersonate": "chrome-test",
    }

    request = httpx.Request(
        "POST",
        "https://example.com/api",
        content=b"hello",
        headers={"x-test": "1"},
        extensions={"timeout": 2.5},
    )
    response = await transport.handle_async_request(request)
    assert response.status_code == 201
    assert response.content == b"ok"
    assert response.headers["x-answer"] == "42"
    assert response.request is request

    session = _FakeCurlSession.created[0]
    assert session.kwargs == {
        "impersonate": "chrome-test",
        "proxy": "http://proxy.example:8080",
        "verify": False,
        "http2": False,
    }
    call = session.requests[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://example.com/api"
    assert call["headers"]["x-test"] == "1"
    assert call["content"] == b"hello"
    assert call["timeout"] == 2.5

    clone = transport.with_proxy("http://other.example:3128")
    assert isinstance(clone, _CurlCffiTransport)
    assert clone is not transport
    assert clone._proxy == "http://other.example:3128"
    assert clone._verify is False
    assert clone._http2 is False
    assert clone._impersonate == "chrome-test"
    assert clone.safe_kwargs()["proxy"] == "http://other.example:3128"


async def test_curl_cffi_transport_default_timeout_and_error(monkeypatch):
    _install_fake_curl_cffi(monkeypatch)
    monkeypatch.setattr(_FakeCurlSession, "result", _FakeCurlResult(200, {"content-type": "text/plain"}, b"ok"))
    monkeypatch.setattr(_FakeCurlSession, "request_error", None)
    _FakeCurlSession.created.clear()

    transport = _CurlCffiTransport(verify=True, http2=True, impersonate="chrome-default")
    await transport.handle_async_request(httpx.Request("GET", "https://example.com/plain"))
    session = _FakeCurlSession.created[0]
    assert session.requests[0]["timeout"] == 30.0

    monkeypatch.setattr(_FakeCurlSession, "request_error", RuntimeError("tls failure"))
    with pytest.raises(httpx.HTTPError, match="curl_cffi request failed: tls failure"):
        await transport.handle_async_request(httpx.Request("GET", "https://example.com/plain"))


# --- proxy ----------------------------------------------------------------------


def test_proxy_descriptor_helpers():
    plain = ProxyDescriptor(url="http://proxy.example:3128")
    proxy = plain.as_httpx()
    assert isinstance(proxy, httpx.Proxy)
    assert str(proxy.url) == "http://proxy.example:3128"
    assert proxy.auth is None
    assert hash(plain) == hash(ProxyDescriptor(url="http://proxy.example:3128"))
    assert plain.as_httpx() is not proxy

    with_creds = ProxyDescriptor(url="http://proxy.example:3128", username="alice", password="s3cret")
    auth_proxy = with_creds.as_httpx()
    assert isinstance(auth_proxy, httpx.Proxy)
    assert str(auth_proxy.url) == "http://proxy.example:3128"
    assert auth_proxy.auth == ("alice", "s3cret")


def test_proxy_chain_from_settings_filters_entries(tmp_path):
    settings = _settings(
        tmp_path,
        proxy_list=(
            " , http://127.0.0.1:8080, https:///nohost, "
            "http://alice:pw@proxy.example:3128, http://[::1], "
            "http://10.0.0.1:3128, http://escape.example:8000 "
        ),
        allow_private_networks=False,
        proxy_rotate_strategy="round_robin",
        proxy_required=True,
        proxy_health_url="https://health.example/check",
    )
    chain = ProxyChain.from_settings(settings)
    assert chain.is_configured() is True
    assert [d.url for d in chain.descriptors] == [
        "http://alice:pw@proxy.example:3128",
        "http://escape.example:8000",
    ]
    assert chain.descriptors[0].username == "alice"
    assert chain.descriptors[0].password == "pw"
    assert chain.strategy == "round_robin"
    assert chain.required is True
    assert chain.health_url == "https://health.example/check"
    assert chain.allow_private_networks is False

    private = ProxyChain.from_settings(
        _settings(tmp_path, proxy_list="http://127.0.0.1:8080,http://10.0.0.1:3128", allow_private_networks=True)
    )
    assert [d.url for d in private.descriptors] == ["http://127.0.0.1:8080", "http://10.0.0.1:3128"]
    assert private.allow_private_networks is True

    empty = ProxyChain.from_settings(_settings(tmp_path))
    assert empty.is_configured() is False
    assert empty.descriptors == []


async def test_proxy_chain_pick_strategies_and_required(monkeypatch):
    empty = ProxyChain()
    assert await empty.pick("example.com") is None

    required = ProxyChain(required=True)
    with pytest.raises(FetchError, match="no healthy proxy available") as exc_info:
        await required.pick("example.com")
    assert exc_info.value.retryable is True

    p1 = ProxyDescriptor("http://p1.example")
    p2 = ProxyDescriptor("http://p2.example")
    single = ProxyChain(descriptors=[p1], strategy="per_host")
    assert await single.pick("a.example") is p1
    assert single._per_host["a.example"] is p1
    assert await single.pick("a.example") is p1
    assert await single.pick() is p1

    monkeypatch.setattr(proxy_module.time, "time_ns", lambda: 0)
    both = ProxyChain(descriptors=[p1, p2], strategy="per_host")
    first = await both.pick("b.example")
    assert first in (p1, p2)
    assert await both.pick("b.example") is first
    await both.mark_failed(first)
    second = await both.pick("b.example")
    assert second is not first
    assert both._per_host["b.example"] is second
    assert second.healthy is True

    all_bad = ProxyChain(descriptors=[ProxyDescriptor("http://down.example", healthy=False)], required=True)
    with pytest.raises(FetchError, match="no healthy proxy available"):
        await all_bad.pick("example.com")

    p3 = ProxyDescriptor("http://p3.example")
    p4 = ProxyDescriptor("http://p4.example")
    rr = ProxyChain(descriptors=[p3, p4], strategy="round_robin")
    picks = [await rr.pick("host.example") for _ in range(4)]
    assert picks == [p3, p4, p3, p4]
    assert rr._round_robin == 4

    p5 = ProxyDescriptor("http://p5.example")
    p6 = ProxyDescriptor("http://p6.example")
    rnd = ProxyChain(descriptors=[p5, p6], strategy="random")
    monkeypatch.setattr(proxy_module.time, "time_ns", lambda: 3)
    assert await rnd.pick("any.example") is p6
    monkeypatch.setattr(proxy_module.time, "time_ns", lambda: 2)
    assert await rnd.pick() is p5


async def test_proxy_chain_health_check_and_tracking(monkeypatch):
    p_good = ProxyDescriptor("http://p-good.example:8080")
    p_good.failure_count = 2
    p_204 = ProxyDescriptor("http://p-204.example:8080")
    p_500 = ProxyDescriptor("http://p-500.example:8080")
    p_err = ProxyDescriptor("http://p-err.example:8080")
    chain = ProxyChain(
        descriptors=[p_good, p_204, p_500, p_err],
        health_url="https://health.example/default",
    )
    outcomes: list[Any] = [200, 204, 500, RuntimeError("connection refused")]
    created: list[FakeHealthClient] = []

    class FakeHealthClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.outcome = outcomes.pop(0)
            self.urls: list[str] = []
            created.append(self)

        async def __aenter__(self) -> FakeHealthClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        async def get(self, url: str) -> Any:
            self.urls.append(url)
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return types.SimpleNamespace(status_code=self.outcome)

    monkeypatch.setattr(proxy_module.httpx, "AsyncClient", FakeHealthClient)

    healthy = await chain.health_check()
    assert healthy == [p_good, p_204]
    assert p_good.healthy is True
    assert p_good.failure_count == 0
    assert p_204.healthy is True
    assert p_500.healthy is False
    assert p_500.failure_count == 1
    assert p_500.last_failure > 0
    assert p_err.healthy is False
    assert p_err.failure_count == 1
    assert len(created) == 4
    for client in created:
        assert client.urls == ["https://health.example/default"]
        assert client.kwargs["follow_redirects"] is False
        assert isinstance(client.kwargs["proxy"], httpx.Proxy)
        assert client.kwargs["timeout"].connect == 5
        assert client.kwargs["timeout"].read == 10

    tracked = ProxyDescriptor("http://tracked.example:8080")
    tracker = ProxyChain(descriptors=[tracked])
    await tracker.mark_failed(tracked)
    assert tracked.healthy is False
    assert tracked.failure_count == 1
    assert tracked.last_failure > 0
    last_failure = tracked.last_failure
    tracker.mark_healthy(tracked)
    assert tracked.healthy is True
    assert tracked.failure_count == 0
    assert tracked.last_failure == last_failure

    outcomes[:] = [200]
    fresh = ProxyDescriptor("http://fresh.example:8080", healthy=False)
    probe_chain = ProxyChain(descriptors=[fresh])
    await probe_chain.health_check("https://probe.example/ping")
    assert fresh.healthy is True
    assert created[-1].urls == ["https://probe.example/ping"]


def test_proxy_chain_build_auth():
    chain = ProxyChain()
    assert chain.build_auth(None) is None
    assert chain.build_auth(ProxyDescriptor("http://proxy.example:3128")) is None
    user_only = ProxyDescriptor("http://alice@proxy.example:3128", username="alice")
    assert chain.build_auth(user_only) == {"server": "http://alice@proxy.example:3128"}
    pass_only = ProxyDescriptor("http://:pw@proxy.example:3128", password="pw")
    assert chain.build_auth(pass_only) == {"server": "http://:pw@proxy.example:3128"}
    full = ProxyDescriptor("http://alice:pw@proxy.example:3128", username="alice", password="pw")
    assert chain.build_auth(full) == {"server": "http://proxy.example:3128"}


# --- redaction ------------------------------------------------------------------


def test_redaction_non_dict_and_empty_normalised_tokens():
    assert is_secret_element("not a dict") is False
    assert is_secret_element(None) is False
    assert is_secret_element({"name": "---"}) is False
    assert is_secret_element({"password": "ignored"}) is False
    assert is_secret_element({"input_type": "PASSWORD"}) is True
    assert is_secret_element({"autocomplete": "cc-number"}) is True
    assert is_secret_element({"id": "user_password"}) is True
    assert is_secret_element({"selector": ".security-code"}) is True
    assert is_secret_element({"placeholder": "Enter card number"}) is True
    assert is_secret_element({"name": "order number"}) is False

    assert is_secret_autocomplete("one-time-code") is True
    assert is_secret_autocomplete("off") is False
    assert redact_values("abc123 and abc and ", ["abc", "abc123", ""]) == "REDACTED and REDACTED and "


# --- journal --------------------------------------------------------------------


def test_journal_reader_skips_blank_invalid_and_idless_lines(tmp_path):
    path = tmp_path / "journal.jsonl"
    valid = {"entry_id": "fx_valid", "entry_type": "effect", "status": "ok", "updated_at": 1.0, "tenant": "t"}
    path.write_text(
        "\n".join(
            [
                "",
                "   ",
                "[1, 2, 3]",
                json.dumps({"entry_id": ""}),
                json.dumps({"entry_type": "effect"}),
                json.dumps(valid),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    journal = TaskJournal(path)
    assert list(journal._entries) == ["fx_valid"]
    assert journal._entries["fx_valid"]["status"] == "ok"
    assert journal.uncertain_effects() == []


def test_journal_refresh_ignores_unreadable_disk(tmp_path, monkeypatch):
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path)
    journal._entries["keep"] = {"entry_id": "keep", "status": "ok"}
    journal._line_count = 1

    def fail_read() -> Any:
        raise OSError("disk unreadable")

    monkeypatch.setattr(journal, "_read_disk", fail_read)
    journal._refresh_from_disk()
    assert list(journal._entries) == ["keep"]
    assert journal._line_count == 1


def test_journal_load_swallows_compaction_failure(tmp_path, monkeypatch):
    path = tmp_path / "journal.jsonl"
    active = {"entry_id": "fx_active", "entry_type": "effect", "status": "intent", "updated_at": 1.0}
    path.write_text(json.dumps(active) + "\n", encoding="utf-8")

    def fail_compact(self: TaskJournal, entries: Any = None) -> None:
        raise OSError("cannot replace journal")

    monkeypatch.setattr(TaskJournal, "_compact", fail_compact)
    journal = TaskJournal(path)
    effects = journal.uncertain_effects()
    assert len(effects) == 1
    assert effects[0]["entry_id"] == "fx_active"
    assert effects[0]["status"] == "uncertain"
    assert effects[0]["recovered"] is True


def test_journal_compact_cleans_up_temp_file_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path)
    entry_id = journal.effect_intent(tenant="t", session_id="s", action_hash="h", kind="click")
    assert entry_id.startswith("fx_")

    def fail_replace(src: Any, dst: Any) -> None:
        raise OSError("replace failed")

    def fail_unlink(self: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError("unlink failed")

    monkeypatch.setattr(journal_module.os, "replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(OSError, match="replace failed"):
        journal._compact()
    monkeypatch.undo()
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers
    for leftover in leftovers:
        leftover.unlink()


def test_journal_update_ignores_empty_and_missing_ids(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path)
    journal._update("")
    journal._update("missing_id", status="ok")
    assert journal._entries == {}
    assert not path.exists()


# --- captcha --------------------------------------------------------------------


class _BrokenTextResponse:
    status_code = 503
    headers: dict[str, str] = {}

    @property
    def text(self) -> str:
        raise RuntimeError("text unavailable")


class _GoodSolver:
    instances = 0
    calls: list[dict[str, Any]] = []

    def __init__(self) -> None:
        type(self).instances += 1

    async def solve(
        self,
        *,
        url: str,
        headers: dict[str, str],
        block_type: Any,
        proxy: str | None = None,
    ) -> dict[str, Any] | None:
        type(self).calls.append({"url": url, "headers": headers, "block_type": block_type, "proxy": proxy})
        return {"cookies": {"cf_clearance": "token"}}


class _RaisingSolver:
    async def solve(
        self,
        *,
        url: str,
        headers: dict[str, str],
        block_type: Any,
        proxy: str | None = None,
    ) -> dict[str, Any] | None:
        raise RuntimeError("solver crashed")


def test_captcha_get_text_error_fallback_and_detector_paths():
    assert captcha_module._get_text(_BrokenTextResponse(), None) == ""  # type: ignore[arg-type]
    assert captcha_module._get_text(None, None) == ""
    assert captcha_module._get_text(None, "explicit") == "explicit"
    assert BotBlockDetector(enabled=False).detect(None, "captcha") == (False, None)

    detector = BotBlockDetector()
    datadome = types.SimpleNamespace(status_code=403, headers={"x-datadome": "1"})
    assert detector.detect(datadome, "hello") == (True, "datadome")  # type: ignore[arg-type]
    datadome_server = types.SimpleNamespace(status_code=403, headers={"server": "x-dd"})
    assert detector.detect(datadome_server, "hello") == (True, "datadome")  # type: ignore[arg-type]
    cloudflare = types.SimpleNamespace(status_code=403, headers={"server": "cloudflare"})
    assert detector.detect(cloudflare, "hello") == (True, "cloudflare")  # type: ignore[arg-type]
    generic_407 = types.SimpleNamespace(status_code=407, headers={})
    assert detector.detect(generic_407, "please solve this CAPTCHA") == (True, "generic")  # type: ignore[arg-type]
    generic_401 = types.SimpleNamespace(status_code=401, headers={})
    assert detector.detect(generic_401, "captcha required") == (True, "generic")  # type: ignore[arg-type]
    broken = detector.detect(_BrokenTextResponse(), None)  # type: ignore[arg-type]
    assert broken == (False, None)


async def test_solver_registry_loads_classes_instances_and_handles_failures(monkeypatch):
    _GoodSolver.instances = 0
    _GoodSolver.calls.clear()
    module = types.ModuleType("fake_captcha_solver_mod")
    module.GoodSolver = _GoodSolver  # type: ignore[attr-defined]
    module.BadObject = object()  # type: ignore[attr-defined]
    module.RaisingSolver = _RaisingSolver  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_captcha_solver_mod", module)

    registry = SolverRegistry(hook_path="fake_captcha_solver_mod.GoodSolver")
    assert registry.is_configured() is True
    assert _GoodSolver.instances == 1
    registry._load()
    assert _GoodSolver.instances == 1
    result = await registry.solve(
        url="https://example.com/",
        headers={"user-agent": "x"},
        block_type="cloudflare",
        proxy="http://proxy:8080",
    )
    assert result == {"cookies": {"cf_clearance": "token"}}
    assert _GoodSolver.calls[-1] == {
        "url": "https://example.com/",
        "headers": {"user-agent": "x"},
        "block_type": "cloudflare",
        "proxy": "http://proxy:8080",
    }

    instance = _GoodSolver()
    module.GoodInstance = instance  # type: ignore[attr-defined]
    instance_registry = SolverRegistry(hook_path="fake_captcha_solver_mod.GoodInstance")
    assert instance_registry.is_configured() is True
    assert instance_registry._hook is instance
    assert await instance_registry.solve(url="https://example.com/", headers={}, block_type="generic") == {
        "cookies": {"cf_clearance": "token"}
    }

    empty = SolverRegistry()
    assert empty.is_configured() is False
    assert await empty.solve(url="https://example.com/", headers={}, block_type="generic") is None

    bad_object = SolverRegistry(hook_path="fake_captcha_solver_mod.BadObject")
    assert bad_object.is_configured() is False
    assert await bad_object.solve(url="https://example.com/", headers={}, block_type="generic") is None

    missing = SolverRegistry(hook_path="no_such_module_xyz.Hook")
    assert missing.is_configured() is False
    missing._load()

    missing_attr = SolverRegistry(hook_path="fake_captcha_solver_mod.Missing")
    assert missing_attr.is_configured() is False

    raising = SolverRegistry(hook_path="fake_captcha_solver_mod.RaisingSolver")
    assert raising.is_configured() is True
    assert await raising.solve(url="https://example.com/", headers={}, block_type="datadome") is None


# --- snapshot gaps --------------------------------------------------------------


def test_snapshot_hidden_styles_roles_select_and_truncation():
    html = (
        "<html><body>"
        "<div style='display: none'><a href='/styled'>Styled hidden link</a></div>"
        "<div style='visibility: hidden'><a href='/vis'>Visibility hidden link</a></div>"
        "<div role='button' aria-label='Custom button'>Click</div>"
        "<textarea name='notes'>Hello\nworld</textarea>"
        "<select name='country'><option value='fr' selected>France</option><option value='es'>Spain</option></select>"
        "<input type='checkbox' name='agree' aria-label='Agree' checked>"
        "</body></html>"
    )
    snap = build_snapshot(html, "https://example.com/", max_tokens=2000)
    names = [element.name for element in snap.elements]
    assert "Styled hidden link" not in names
    assert "Visibility hidden link" not in names
    by_name = {element.name: element for element in snap.elements}
    assert by_name["Custom button"].role == "button"
    assert by_name["notes"].value == "Hello\nworld"
    assert by_name["country"].value == "France"
    assert by_name["country"].options == ["France", "Spain"]
    assert by_name["Agree"].checked is True

    assert build_snapshot("   ", "https://example.com/").kind == "blank"
    assert build_snapshot("", "https://example.com/").kind == "blank"

    links = "".join(f'<a href="/p{i}">{"Long name " * 20}{i}</a>' for i in range(30))
    truncated = build_snapshot(f"<html><body>{links}</body></html>", "https://example.com/", max_tokens=200)
    assert truncated.truncated is True
    assert 0 < len(truncated.elements) < 30
