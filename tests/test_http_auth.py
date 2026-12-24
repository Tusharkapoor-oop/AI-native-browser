from __future__ import annotations

import argparse

import pytest
from pydantic import ValidationError

from weblens.cli import (
    _ApiKeyAuth,
    _BearerAuth,
    _format_validation_error,
    _is_browser_dashboard_request,
    _is_public_http_request,
    _RateLimit,
    _readiness_payload,
    _SecurityHeaders,
    _serve_http,
)
from weblens.config import Settings
from weblens.tenancy import ApiKeyRegistry, current_tenant


class DummyApp:
    def __init__(self):
        self.calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


class TenantApp:
    def __init__(self):
        self.scope_tenant = None
        self.context_tenant = None

    async def __call__(self, scope, receive, send):
        state = scope.get("state") or {}
        self.scope_tenant = state.get("tenant_id")
        self.context_tenant = current_tenant.get()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _invoke(
    app,
    headers,
    scope_type="http",
    path="",
    client=("127.0.0.1", 1234),
    state=None,
):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": scope_type,
        "headers": headers,
        "path": path,
        "client": client,
        "state": state or {},
    }
    await app(scope, receive, send)
    return messages


async def test_bearer_middleware_rejects_missing_and_wrong_tokens():
    inner = DummyApp()
    app = _BearerAuth(inner, "secret-token")

    for headers in ([], [(b"authorization", b"Bearer wrong")]):
        messages = await _invoke(app, headers)
        assert messages[0]["status"] == 401
        assert messages[1]["body"] == b'{"error":"unauthorized"}'
        assert any(name == b"www-authenticate" for name, _ in messages[0]["headers"])
    assert inner.calls == 0


async def test_bearer_middleware_accepts_exact_token():
    inner = DummyApp()
    app = _BearerAuth(inner, "secret-token")
    messages = await _invoke(app, [(b"authorization", b"Bearer secret-token")])
    assert messages[0]["status"] == 200
    assert inner.calls == 1


async def test_bearer_middleware_ignores_non_http_scopes():
    inner = DummyApp()
    app = _BearerAuth(inner, "secret-token")
    await _invoke(app, [], scope_type="lifespan")
    assert inner.calls == 1


async def test_bearer_middleware_allows_public_health_checks():
    inner = DummyApp()
    app = _BearerAuth(inner, "secret-token")
    messages = await _invoke(app, [], path="/healthz")
    assert messages[0]["status"] == 200
    assert inner.calls == 1


async def test_api_key_auth_binds_tenant_and_resets_context():
    registry = ApiKeyRegistry({"acme": "12345678", "beta": "abcdefgh"})
    inner = TenantApp()
    app = _ApiKeyAuth(inner, registry)

    messages = await _invoke(app, [(b"authorization", b"Bearer abcdefgh")])
    assert messages[0]["status"] == 200
    assert inner.scope_tenant == "beta"
    assert inner.context_tenant == "beta"
    assert current_tenant.get() == "default"

    messages = await _invoke(app, [(b"x-api-key", b"12345678")])
    assert messages[0]["status"] == 200
    assert inner.scope_tenant == "acme"


async def test_api_key_auth_rejects_unknown_keys_and_keeps_health_public():
    inner = DummyApp()
    app = _ApiKeyAuth(inner, ApiKeyRegistry({"acme": "12345678"}))
    messages = await _invoke(app, [(b"authorization", b"Bearer nope")])
    assert messages[0]["status"] == 401
    assert inner.calls == 0
    messages = await _invoke(app, [], path="/healthz")
    assert messages[0]["status"] == 200
    assert inner.calls == 1


async def test_api_key_auth_rate_limits_repeated_failures():
    app = _ApiKeyAuth(
        DummyApp(),
        ApiKeyRegistry({"acme": "12345678"}),
        failure_limit=1,
    )
    first = await _invoke(app, [(b"authorization", b"Bearer wrong")])
    second = await _invoke(app, [(b"authorization", b"Bearer wrong")])
    assert first[0]["status"] == 401
    assert second[0]["status"] == 429
    headers = dict(second[0]["headers"])
    assert int(headers[b"retry-after"]) >= 1
    assert headers[b"x-ratelimit-limit"] == b"1"


async def test_rate_limit_is_per_tenant_and_emits_headers():
    app = _RateLimit(
        DummyApp(),
        limit=10,
        window_s=60,
        tenant_limits={"acme": 1, "beta": 2},
    )
    acme = await _invoke(app, [], state={"tenant_id": "acme"})
    assert acme[0]["status"] == 200
    assert dict(acme[0]["headers"])[b"x-ratelimit-limit"] == b"1"
    assert (await _invoke(app, [], state={"tenant_id": "acme"}))[0]["status"] == 429

    assert (await _invoke(app, [], state={"tenant_id": "beta"}))[0]["status"] == 200
    assert (await _invoke(app, [], state={"tenant_id": "beta"}))[0]["status"] == 200
    assert (await _invoke(app, [], state={"tenant_id": "beta"}))[0]["status"] == 429


async def test_rate_limit_ignores_ip_when_tenant_is_authenticated():
    app = _RateLimit(DummyApp(), limit=1, window_s=60)
    first = await _invoke(
        app,
        [(b"x-forwarded-for", b"203.0.113.7")],
        state={"tenant_id": "acme"},
    )
    second = await _invoke(
        app,
        [(b"x-forwarded-for", b"198.51.100.9")],
        state={"tenant_id": "acme"},
    )
    assert first[0]["status"] == 200
    assert second[0]["status"] == 429


async def test_security_headers_are_added_to_responses():
    messages = await _invoke(_SecurityHeaders(DummyApp()), [])
    headers = dict(messages[0]["headers"])
    assert headers[b"strict-transport-security"].startswith(b"max-age=")
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert headers[b"x-frame-options"] == b"DENY"


async def test_rate_limit_returns_429_after_burst():
    inner = DummyApp()
    app = _RateLimit(inner, limit=2, window_s=60)
    first = await _invoke(app, [])
    second = await _invoke(app, [])
    third = await _invoke(app, [])
    assert first[0]["status"] == 200
    assert second[0]["status"] == 200
    assert third[0]["status"] == 429
    assert inner.calls == 2
    assert any(name == b"retry-after" for name, _ in third[0]["headers"])


async def test_rate_limit_uses_the_trusted_forwarded_address():
    inner = DummyApp()
    app = _RateLimit(inner, limit=1, window_s=60)
    first = await _invoke(app, [(b"x-forwarded-for", b"spoofed-one, 203.0.113.7")])
    second = await _invoke(app, [(b"x-forwarded-for", b"spoofed-two, 203.0.113.7")])
    assert first[0]["status"] == 200
    assert second[0]["status"] == 429
    assert inner.calls == 1


def test_non_loopback_http_refuses_without_token(capsys):
    args = argparse.Namespace(
        host="0.0.0.0",
        port=8765,
        token=None,
        allow_insecure=False,
        stateless=False,
    )
    assert _serve_http(args) == 2
    err = capsys.readouterr().err
    assert "refusing to bind" in err
    assert "--token" in err


def test_readyz_is_public_and_read_only():
    assert _is_public_http_request({"method": "GET", "path": "/readyz"})
    assert _is_public_http_request({"method": "HEAD", "path": "/readyz"})
    assert not _is_public_http_request({"method": "POST", "path": "/readyz"})
    assert not _is_public_http_request({"method": "GET", "path": "/readyz/extra"})
    assert not _is_public_http_request({"method": "GET", "path": "/metrics"})


def test_root_action_defaulting_to_search_is_not_public():
    # The demo handler defaults a missing/blank action to "search", so a bare
    # ``q`` with no action runs a search and must not bypass auth/limits. The
    # empty landing page stays public.
    assert _is_public_http_request({"method": "GET", "path": "/"})
    assert _is_public_http_request({"method": "GET", "path": "/", "query_string": b"action=about"})
    assert not _is_public_http_request({"method": "GET", "path": "/", "query_string": b"q=secret"})
    assert not _is_public_http_request(
        {"method": "GET", "path": "/", "query_string": b"action=&q=secret"}
    )
    assert not _is_public_http_request(
        {"method": "GET", "path": "/", "query_string": b"action=search&q=secret"}
    )


def test_validation_error_summary_never_echoes_api_keys():
    with pytest.raises(ValidationError) as info:
        Settings(api_keys='{"me": "super-secret-key", broken')
    summary = _format_validation_error(info.value)
    assert "super-secret-key" not in summary
    assert "api_keys" in summary


async def test_bearer_middleware_allows_readyz():
    inner = DummyApp()
    app = _BearerAuth(inner, "secret-token")
    messages = await _invoke(app, [], path="/readyz")
    assert messages[0]["status"] == 200
    assert inner.calls == 1


def test_browser_dashboard_path_predicate():
    assert _is_browser_dashboard_request({"path": "/browser"})
    assert _is_browser_dashboard_request({"path": "/browser/"})
    assert _is_browser_dashboard_request({"path": "/browser/api/login"})
    assert _is_browser_dashboard_request({"path": "/browser/api/activity"})
    assert not _is_browser_dashboard_request({"path": "/browserish"})
    assert not _is_browser_dashboard_request({"path": "/mcp"})
    assert not _is_browser_dashboard_request({"path": "/browser/../mcp"})
    assert not _is_browser_dashboard_request({"path": "/browser//api/login"})
    assert not _is_browser_dashboard_request({"path": "/browser/./api/login"})
    assert not _is_browser_dashboard_request({"path": None})
    assert not _is_browser_dashboard_request({})


async def test_api_key_auth_lets_dashboard_reach_its_own_gate():
    inner = DummyApp()
    app = _ApiKeyAuth(inner, ApiKeyRegistry({"acme": "12345678"}))
    for path in ("/browser", "/browser/", "/browser/api/login", "/browser/api/activity", "/browser/api/execute"):
        messages = await _invoke(app, [], path=path)
        assert messages[0]["status"] == 200, path
    assert inner.calls == 5


async def test_api_key_auth_still_guards_sibling_and_traversal_paths():
    inner = DummyApp()
    app = _ApiKeyAuth(inner, ApiKeyRegistry({"acme": "12345678"}))
    for path in ("/browserish", "/mcp", "/metrics", "/browser/../mcp", "/browser//api/login", "/browser/./api/login"):
        messages = await _invoke(app, [], path=path)
        assert messages[0]["status"] == 401, path
    assert inner.calls == 0


async def test_readiness_payload_is_ready_when_cache_and_providers_respond():
    class Cache:
        async def stats_async(self):
            return {"backend": "sqlite"}

    class Router:
        provider_names = ["wikipedia"]

    class Service:
        cache = Cache()
        router = Router()

    payload, status = await _readiness_payload(Service())
    assert status == 200
    assert payload["status"] == "ready"
    assert payload["checks"] == {"cache": True, "providers": True}


async def test_readiness_payload_is_503_when_a_check_fails():
    class Cache:
        def stats(self):
            raise RuntimeError("cache unavailable")

    class Router:
        provider_names = []

    class Service:
        cache = Cache()
        router = Router()

    payload, status = await _readiness_payload(Service())
    assert status == 503
    assert payload["status"] == "not_ready"
    assert payload["checks"] == {"cache": False, "providers": False}
