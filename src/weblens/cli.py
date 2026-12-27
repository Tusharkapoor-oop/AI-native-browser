"""Command-line interface: serve MCP, call tools directly, measure schemas."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
import sys
import time
from typing import Any
from urllib.parse import parse_qs

from pydantic import ValidationError

from . import __version__
from .config import _DEFAULT_ALLOWED_HOSTS, Settings, get_settings
from .ratelimit import TenantRateLimiter, rate_limit_key, trusted_client_ip
from .service import WebLens
from .tenancy import ApiKeyRegistry, current_tenant
from .tokens import count_json_tokens, count_tokens


def _configure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass


def _configure_logging(level: str | None) -> None:
    """Apply a CLI/env log level to the process loggers.

    Importing the MCP SDK installs a handler through ``logging.basicConfig``;
    later calls with another level are silently ignored when handlers already
    exist. ``--log-level`` would therefore only change uvicorn's logger while
    WebLens telemetry kept logging at INFO. Set the level explicitly on the
    root and ``weblens`` loggers (keeping whatever handler is installed).
    """
    import logging

    if not level:
        return
    numeric = logging.getLevelName(level.upper())
    if not isinstance(numeric, int):
        return
    logging.getLogger().setLevel(numeric)
    logging.getLogger("weblens").setLevel(numeric)


def _emit(payload: dict[str, Any], pretty: bool) -> None:
    if pretty:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))


def _is_public_http_request(scope: dict[str, Any]) -> bool:
    """Allow only passive health views to bypass auth and rate limits.

    The demo handler treats a missing or blank ``action`` as ``search``, so this
    check must apply the same default. Otherwise ``GET /?q=...`` would skip the
    key check and the limiter while still running a search.
    """
    if scope.get("method", "GET").upper() not in {"GET", "HEAD"}:
        return False
    path = scope.get("path")
    if path in {"/healthz", "/readyz"}:
        return True
    if path != "/":
        return False
    raw_query = scope.get("query_string") or b""
    query = raw_query.decode("latin-1") if isinstance(raw_query, bytes) else str(raw_query)
    params = parse_qs(query)

    def _last(name: str) -> str:
        # Starlette's request.query_params.get() returns the *last* duplicate
        # value. Matching the first value let ``?action=about&action=search``
        # look public here while the demo handler ran a search.
        values = params.get(name) or [""]
        return str(values[-1]).strip().lower()

    action = _last("action")
    if not action:
        # The demo handler defaults a blank action to "search" and only runs a
        # search when ``q`` is non-empty. Keep the landing page public, but a
        # query with no action is a search and must not skip auth/limits.
        return not _last("q")
    return action not in {"search", "extract", "research"}


def _is_browser_dashboard_request(scope: dict[str, Any]) -> bool:
    """True for requests owned by the opt-in ``/browser`` dashboard.

    The dashboard is mounted on the same app but enforces its own gate: an API
    key header or HttpOnly cookie on data routes, the Host allowlist everywhere,
    and CSRF + Origin on mutations. Its sign-in form exists precisely because a
    top-level navigation cannot attach an API-key header, so the MCP middleware
    must let these paths reach that gate instead of answering 401 first. Every
    other path still requires the MCP credential. Traversal and duplicate-slash
    shapes are refused here so the prefix cannot reach a sibling route.
    """
    path = scope.get("path")
    if not isinstance(path, str):
        return False
    if path in {"/browser", "/browser/"}:
        return True
    if not path.startswith("/browser/"):
        return False
    segments = path.split("/")
    return ".." not in segments and "." not in segments[2:] and "//" not in path


def _format_validation_error(exc: ValidationError) -> str:
    """Summarise a settings ValidationError without echoing raw input values.

    Pydantic includes ``input_value`` by default, which for a malformed
    ``WEBLENS_API_KEYS`` value means every configured key printed to stderr.
    Keep only field locations and messages.
    """
    parts: list[str] = []
    for item in exc.errors():
        loc = ".".join(str(part) for part in item.get("loc", ()) or ())
        message = str(item.get("msg", "invalid"))
        parts.append(f"{loc}: {message}" if loc else message)
    return "; ".join(parts) or "invalid configuration"


async def _call(service: WebLens, args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "search":
        return await service.search(
            args.query,
            max_results=args.max_results,
            freshness=args.freshness,
            domains=args.domain,
            exclude_domains=args.exclude_domain,
            max_tokens=args.max_tokens,
        )
    if args.command == "extract":
        return await service.extract(args.url, query=args.query, max_tokens=args.max_tokens, full=args.full)
    if args.command == "crawl":
        return await service.crawl_site(
            args.url,
            mode=args.mode,
            max_pages=args.max_pages,
            max_depth=args.max_depth,
            query=args.query,
            max_tokens=args.max_tokens,
        )
    if args.command == "research":
        return await service.deep_research(args.query, max_tokens=args.max_tokens)
    if args.command == "synthesize":
        return await service.synthesize(
            args.query,
            max_tokens=args.max_tokens,
            max_hops=args.max_hops,
        )
    if args.command == "doctor":
        return await service.doctor(live=args.live)
    raise RuntimeError(f"unknown command {args.command}")


async def _run_command(args: argparse.Namespace) -> int:
    service = WebLens()
    try:
        payload = await _call(service, args)
    finally:
        await service.close()
    _emit(payload, getattr(args, "pretty", False))
    if getattr(args, "command", None) == "doctor" and not payload.get("ok", True):
        return 1
    return 1 if payload.get("status") == "error" else 0


async def _run_cache(args: argparse.Namespace) -> int:
    from .cache import build_cache

    cache = build_cache(Settings())
    try:
        stats_fn = getattr(cache, "stats_async", None)
        stats = await stats_fn() if stats_fn is not None else cache.stats()
        path_value = getattr(cache, "path", None)
        path = str(path_value) if path_value is not None else None
        if args.cache_command == "stats":
            payload: dict[str, Any] = {
                "status": "ok",
                "path": path,
                **stats,
            }
        else:
            removed = await (cache.clear() if args.all else cache.purge())
            stats_fn = getattr(cache, "stats_async", None)
            stats = await stats_fn() if stats_fn is not None else cache.stats()
            payload = {
                "status": "ok",
                "path": path,
                "scope": "all" if args.all else "expired",
                "removed": removed,
                **stats,
            }
    finally:
        aclose = getattr(cache, "aclose", None)
        if aclose is not None:
            await aclose()
        else:
            cache.close()
    _emit(payload, getattr(args, "pretty", False))
    return 0


async def _serve_stdio(args: argparse.Namespace | None = None) -> None:
    from .mcp_server import build_server

    service = WebLens()
    profile = getattr(args, "profile", None) if args else None
    server = build_server(service, profile=profile)
    # build_server reaches the MCP SDK, whose first import calls
    # ``logging.basicConfig`` and resets the root level to INFO. Apply the
    # requested level afterwards so --log-level / WEBLENS_LOG_LEVEL sticks.
    _configure_logging(getattr(args, "log_level", None) if args else None)
    try:
        await service.prewarm()
        await server.run_stdio_async()
    finally:
        await service.close()


class _ApiKeyAuth:
    """ASGI bearer / X-API-Key check that binds a tenant to the request.

    Only this middleware turns a secret into an identity. Tool handlers read
    the identity from ``current_tenant`` and never accept a tenant id from the
    caller.
    """

    PUBLIC_PATHS = frozenset({"/", "/healthz"})

    def __init__(
        self,
        app,
        registry: ApiKeyRegistry,
        *,
        failure_limit: int = 60,
        max_failure_buckets: int = 10_000,
        trust_proxy_headers: bool = False,
    ):
        self.app = app
        self.registry = registry
        self.trust_proxy_headers = trust_proxy_headers
        # Authenticated requests are metered by the tenant limiter downstream.
        # Failed attempts never reach it, so they get a separate IP-scoped
        # budget. Without this, a flood of bad keys would bypass backpressure.
        self.failures = TenantRateLimiter(
            failure_limit,
            window_s=60.0,
            max_buckets=max_failure_buckets,
        )

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        if _is_public_http_request(scope) or _is_browser_dashboard_request(scope):
            return await self.app(scope, receive, send)

        raw_state = scope.get("state")
        state = dict(raw_state) if isinstance(raw_state, dict) else {}
        base = state.get("settings") or get_settings()
        # Never mutate the cached process-global Settings: another app with a
        # different trust policy may be serving concurrently (or later in the
        # same test process). Give this request its own shallow copy instead.
        custom = getattr(base, "model_copy", None)
        state["settings"] = (
            custom(update={"trust_proxy_headers": self.trust_proxy_headers}) if callable(custom) else base
        )
        scope["state"] = state
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        api_key = headers.get(b"x-api-key", b"").decode("latin-1")
        tenant = self.registry.authenticate_header(authorization, api_key)
        if tenant is None:
            decision = self.failures.check(f"ip:{trusted_client_ip(scope)}")
            if not decision.allowed:
                body = b'{"error":"rate_limited"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            (b"retry-after", str(decision.retry_after).encode()),
                            (b"x-ratelimit-limit", str(decision.limit).encode()),
                            (b"x-ratelimit-remaining", str(decision.remaining).encode()),
                            (b"x-ratelimit-reset", str(decision.reset_after).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            body = b'{"error":"unauthorized"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        state["tenant_id"] = tenant
        # StreamableHTTPSessionManager authorizes existing sessions using the
        # SDK's AuthenticatedUser principal. A digest binds a tenant's rotated
        # keys to the same principal without retaining either API secret here.
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
        from mcp.server.auth.provider import AccessToken

        principal = hashlib.sha256(f"weblens-tenant:{tenant}".encode()).hexdigest()
        scope["user"] = AuthenticatedUser(
            AccessToken(
                token=principal,
                client_id=f"tenant:{tenant}",
                subject=tenant,
                scopes=["weblens"],
            )
        )
        token = current_tenant.set(tenant)
        try:
            return await self.app(scope, receive, send)
        finally:
            current_tenant.reset(token)


class _BearerAuth:
    """Backward-compatible single-token wrapper around :class:`_ApiKeyAuth`."""

    def __init__(self, app, token: str):
        self.app = _ApiKeyAuth(app, ApiKeyRegistry({"default": token}))

    async def __call__(self, scope, receive, send):
        return await self.app(scope, receive, send)


class _RequestBodyTooLarge(Exception):
    """Internal signal that a streamed request body exceeded the configured cap."""


class _RequestBodyLimit:
    """Cap HTTP request bodies on every route, not only the MCP transport.

    The SDK's own limit protects ``/mcp``; the dashboard POST handlers read
    JSON from the outer app, so an authenticated caller could otherwise stream
    an arbitrary-size body into memory. The check runs inside auth/rate-limit
    middleware so an unauthenticated ``/mcp`` request still gets 401 first.
    """

    def __init__(self, app, *, max_bytes: int = 1_048_576):
        self.app = app
        self.max_bytes = max(0, int(max_bytes))

    @staticmethod
    async def _reject(send) -> None:
        body = b'{"error":"request_too_large"}'
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        headers = {name.lower(): value for name, value in scope.get("headers") or []}
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > self.max_bytes:
                    await self._reject(send)
                    return
            except ValueError:
                pass  # malformed lengths are rejected by the server/app
        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                received += len(body)
                if received > self.max_bytes:
                    raise _RequestBodyTooLarge
            return message

        async def tracked_send(message):
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _RequestBodyTooLarge:
            if not started:
                await self._reject(send)
            else:  # pragma: no cover - body reads happen before a response starts
                raise


class _SecurityHeaders:
    """Add browser hardening headers to every HTTP response."""

    _HEADERS = (
        (b"strict-transport-security", b"max-age=31536000; includeSubDomains"),
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
    )

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {name.lower() for name, _ in headers}
                for name, value in self._HEADERS:
                    if name not in present:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        return await self.app(scope, receive, send_with_headers)


def _host_port_matches(host: str, pattern: str) -> bool:
    """True when ``host`` is ``base:<numeric port>`` for a ``base:*`` pattern."""
    base = pattern[:-2]
    if not host.startswith(base + ":"):
        return False
    port = host[len(base) + 1 :]
    return port.isascii() and port.isdigit() and 1 <= len(port) <= 5


class _HostAllowlist:
    """Reject requests whose Host header is not configured for this listener.

    The MCP transport validates ``Host`` on ``/mcp`` only; the plain HTTP
    routes (``/``, ``/healthz``, ``/readyz``, ``/metrics``) bypass that
    transport, so a DNS-rebinding request with a hostile ``Host`` reached
    them and got 200. This middleware applies the same allowlist to every
    route and answers 421 before the request is routed, authenticated or
    rate-limited.
    """

    def __init__(self, app, allowed_hosts: list[str]):
        self.app = app
        self.allowed_hosts = [h.strip().lower() for h in allowed_hosts if h.strip()]

    def _allowed(self, host: str) -> bool:
        host = host.strip().lower()
        if not host:
            return False
        if host in self.allowed_hosts:
            return True
        return any(_host_port_matches(host, allowed) for allowed in self.allowed_hosts if allowed.endswith(":*"))

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        raw_hosts = [value for name, value in scope.get("headers") or [] if name.lower() == b"host"]
        # HTTP requires exactly one Host header. Duplicate Host headers are a
        # request-smuggling signal: an upstream proxy and this server could
        # disagree on which one counts, so reject them instead of picking the
        # first. A bare ``base:`` or non-numeric ``base:evil`` port is rejected
        # too, which the SDK's "host:*" prefix match on /mcp alone would allow.
        if len(raw_hosts) == 1 and self._allowed(raw_hosts[0].decode("latin-1")):
            return await self.app(scope, receive, send)
        body = b'{"error":"invalid_host"}'
        await send(
            {
                "type": "http.response.start",
                "status": 421,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class _RateLimit:
    """Per-tenant (or per-address) token-bucket limiter for the HTTP MCP transport.

    Cloud Run may run multiple instances, so this is a per-instance defense,
    not a replacement for an edge quota. It still stops a single client from
    exhausting a worker and makes the public endpoint fail closed with 429.
    """

    def __init__(
        self,
        app,
        *,
        limit: int = 120,
        window_s: float = 60.0,
        tenant_limits: dict[str, int] | None = None,
        max_buckets: int = 10_000,
        trust_proxy_headers: bool = False,
    ):
        self.app = app
        self.trust_proxy_headers = trust_proxy_headers
        self.limiter = TenantRateLimiter(
            limit,
            window_s=window_s,
            per_tenant=tenant_limits,
            max_buckets=max_buckets,
        )

    @staticmethod
    def _headers(decision) -> list[tuple[bytes, bytes]]:
        return [
            (b"x-ratelimit-limit", str(decision.limit).encode()),
            (b"x-ratelimit-remaining", str(decision.remaining).encode()),
            (b"x-ratelimit-reset", str(decision.reset_after).encode()),
        ]

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        # /readyz stays unauthenticated but is still metered: every probe walks
        # the cache stats query, so an unmetered route is an amplification and
        # SQLite-load vector on a public listener.
        if _is_public_http_request(scope) and scope.get("path") != "/readyz":
            return await self.app(scope, receive, send)

        raw_state = scope.get("state")
        state = dict(raw_state) if isinstance(raw_state, dict) else {}
        base = state.get("settings") or get_settings()
        custom = getattr(base, "model_copy", None)
        state["settings"] = (
            custom(update={"trust_proxy_headers": self.trust_proxy_headers}) if callable(custom) else base
        )
        scope["state"] = state

        decision = self.limiter.check(rate_limit_key(scope))
        headers = self._headers(decision)
        if not decision.allowed:
            body = b'{"error":"rate_limited"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"retry-after", str(decision.retry_after).encode()),
                        *headers,
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                existing = list(message.get("headers") or [])
                existing.extend(headers)
                message = {**message, "headers": existing}
            await send(message)

        return await self.app(scope, receive, send_with_headers)


async def _metrics_response(request):
    """Prometheus exposition of tool/provider/research metrics."""
    from starlette.responses import PlainTextResponse

    from .metrics import METRICS

    return PlainTextResponse(METRICS.prometheus(), media_type="text/plain; version=0.0.4")


async def _readiness_payload(service: WebLens) -> tuple[dict[str, Any], int]:
    """Readiness probe: composition checks that need no network and leak no config.

    ``/healthz`` answers "is the process up"; ``/readyz`` answers "can it serve
    search": the cache backend must respond and at least one provider must be
    composed. A failing check returns 503 so an orchestrator withholds traffic
    instead of sending requests into a broken instance.
    """
    checks: dict[str, bool] = {}
    try:
        stats_fn = getattr(service.cache, "stats_async", None)
        stats = await stats_fn() if stats_fn is not None else service.cache.stats()
        checks["cache"] = isinstance(stats, dict)
    except Exception:
        checks["cache"] = False
    router = getattr(service, "router", None)
    checks["providers"] = bool(getattr(router, "provider_names", None))
    ready = all(checks.values())
    payload = {
        "status": "ready" if ready else "not_ready",
        "service": "weblens",
        "version": __version__,
        "checks": checks,
    }
    return payload, 200 if ready else 503


def _mount_browser_dashboard(app, settings, registry, service) -> bool:
    """Mount the opt-in browser dashboard when every precondition holds.

    Three things must all be true:

    * ``browser_agent_enabled`` - the interactive browser is on at all.
    * ``browser_dashboard_enabled`` - the operator asked for the view.
    * a key registry exists - the dashboard derives the tenant from the API
      key only. Without a registry there is no tenant to derive, so a
      registry-less mount would either reject every request or fall back to
      a shared identity. There is no dashboard whose tenant boundary is
      undefined.

    The one exception is the loopback desktop companion
    (``browser_dashboard_local_access``), which is set only by ``weblens
    tray`` on a loopback bind. It admits browser navigations as the shared
    ``default`` tenant the MCP transport already uses on loopback, so an
    empty registry still has a defined identity and the tray click lands on
    the live feed instead of a sign-in form.

    Returns True when the dashboard was mounted. A refusal is reported on
    stderr rather than raised: a missing optional surface must not stop the
    server from serving the tools that do exist.
    """
    if not getattr(settings, "browser_agent_enabled", False):
        return False
    if not getattr(settings, "browser_dashboard_enabled", False):
        return False
    local_access = bool(getattr(settings, "browser_dashboard_local_access", False))
    if not registry and not local_access:
        print(
            "browser dashboard disabled: no API key registry, so requests cannot be bound to a tenant",
            file=sys.stderr,
        )
        return False
    if not registry:
        registry = ApiKeyRegistry({})

    from .browser.dashboard import create_dashboard

    browser_runtime = service.browser_runtime
    if browser_runtime is None:
        print(
            "browser dashboard disabled: the browser runtime could not be composed",
            file=sys.stderr,
        )
        return False

    dashboard = create_dashboard(settings, registry, runtime=browser_runtime)
    for route in dashboard.routes:
        app.routes.append(route)
    return True


def _tray_precondition_error(settings: Any, registry: Any) -> str | None:
    """Explain why ``--tray`` cannot show the live dashboard, or return None.

    The tray icon's only action is to open ``/browser``. Starting an icon whose
    link 404s is worse than failing fast, so ``serve --http --tray`` refuses
    to start until the dashboard is mountable: the browser agent and dashboard
    flags must both be on, and a key registry must exist so the sign-in form
    has a tenant to bind to.
    """
    missing: list[str] = []
    if not getattr(settings, "browser_agent_enabled", False):
        missing.append("set WEBLENS_BROWSER_AGENT_ENABLED=true")
    if not getattr(settings, "browser_dashboard_enabled", False):
        missing.append("set WEBLENS_BROWSER_DASHBOARD_ENABLED=true")
    if not registry and not getattr(settings, "browser_dashboard_local_access", False):
        missing.append("configure an API key with WEBLENS_API_KEYS or --token")
    if not missing:
        return None
    return (
        "--tray requires the live activity dashboard, which is not mounted: "
        + "; ".join(missing)
        + " (or run `weblens tray` to enable everything with a one-time key)"
    )


def _start_serve_tray(settings: Any, host: str, port: int, uv: Any) -> Any:
    """Start the opt-in tray icon for the running HTTP server.

    The icon's Quit command flips uvicorn's ``should_exit`` flag so the whole
    server shuts down, not just the icon. Any tray failure is reported on
    stderr and otherwise ignored: the server keeps serving without it.
    """
    if not (
        getattr(settings, "browser_agent_enabled", False) and getattr(settings, "browser_dashboard_enabled", False)
    ):
        print(
            "tray dashboard is not mounted: set WEBLENS_BROWSER_AGENT_ENABLED=true and "
            "WEBLENS_BROWSER_DASHBOARD_ENABLED=true to see live activity",
            file=sys.stderr,
        )
    try:
        from .tray import dashboard_url, start_tray

        tray_url = dashboard_url(host, port)
        handle = start_tray(
            tray_url,
            title="WebLens",
            on_quit=lambda: setattr(uv, "should_exit", True),
        )
        print(f"tray icon active; live activity: {tray_url}", file=sys.stderr)
        return handle
    except Exception as exc:
        print(f"tray icon unavailable: {exc}", file=sys.stderr)
        return None


def _serve_http(args: argparse.Namespace) -> int:
    import uvicorn
    from starlette.responses import JSONResponse

    from .mcp_server import build_server

    try:
        settings = Settings()
    except ValidationError as exc:
        print(f"invalid configuration: {_format_validation_error(exc)}", file=sys.stderr)
        return 2
    quickstart = bool(getattr(args, "tray_quickstart", False))
    if quickstart:
        # `weblens tray` is itself the explicit opt-in: it turns on the browser
        # agent and the dashboard without requiring env flags, and defaults the
        # MCP profile to full (handled below) so the browsing tools exist.
        settings = settings.model_copy(
            update={"browser_agent_enabled": True, "browser_dashboard_enabled": True}
        )
    log_level = getattr(args, "log_level", None) or getattr(settings, "log_level", None)
    host = args.host or settings.http_host
    port = args.port or settings.http_port
    tray_requested = bool(getattr(args, "tray", False) or quickstart)
    profile = getattr(args, "profile", None) or ("full" if tray_requested else None)
    if tray_requested and not getattr(args, "http", False):
        print("--tray requires --http so the live activity dashboard is reachable", file=sys.stderr)
        return 2
    token = args.token if args.token is not None else settings.http_token
    keys = dict(settings.api_key_map)
    if token:
        existing = keys.get("default")
        if existing is not None and existing != token:
            # Silently replacing the configured ``default`` key would revoke a
            # working credential (and any tenant-specific limits attached to
            # it). Make the conflict explicit instead.
            print(
                "refusing to overwrite the 'default' API key from WEBLENS_API_KEYS with --token; "
                "remove one of the two or configure a different tenant",
                file=sys.stderr,
            )
            return 2
        keys["default"] = token
    generated_key = ""
    if quickstart and not keys:
        # Local-only convenience: a fresh random key, held in memory and shown
        # once on stderr. It is never written to disk, logs or the dashboard URL.
        generated_key = "wl_" + secrets.token_urlsafe(24)
        keys["default"] = generated_key
    try:
        registry = ApiKeyRegistry(keys)
    except ValueError as exc:
        print(f"invalid API key configuration: {exc}", file=sys.stderr)
        return 2
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if quickstart and loopback:
        # The tray's click opens the dashboard in a browser, which cannot
        # attach an API-key header. On a loopback bind the companion admits
        # that navigation as the shared "default" tenant (same identity as a
        # loopback MCP client); a remote bind never gets this and still needs
        # the key.
        settings = settings.model_copy(update={"browser_dashboard_local_access": True})
    if getattr(settings, "browser_dashboard_local_access", False) and not loopback:
        print(
            "browser dashboard local access is only allowed on a loopback bind "
            "(127.0.0.1, localhost or ::1); remove WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS "
            "or bind loopback",
            file=sys.stderr,
        )
        return 2
    if not loopback and not registry and not args.allow_insecure:
        print(
            "refusing to bind a non-loopback address without an API key or bearer token; "
            "pass --token, set WEBLENS_API_KEYS, or --allow-insecure",
            file=sys.stderr,
        )
        return 2
    if tray_requested:
        tray_problem = _tray_precondition_error(settings, registry)
        if tray_problem is not None:
            print(tray_problem, file=sys.stderr)
            return 2
    if quickstart:
        from .tray import dashboard_url

        dash = dashboard_url(host, port)
        mcp_url = dash.removesuffix("/browser") + "/mcp"
        print(
            f"WebLens tray: dashboard {dash} | MCP {mcp_url} (profile full)",
            file=sys.stderr,
        )
        local_dashboard = bool(getattr(settings, "browser_dashboard_local_access", False))
        if generated_key:
            print(
                f"one-time sign-in key (shown once, also the MCP bearer token): {generated_key}",
                file=sys.stderr,
            )
            if local_dashboard:
                print(
                    "loopback dashboard opens without sign-in; the key above is only for MCP clients",
                    file=sys.stderr,
                )
        elif local_dashboard:
            print(
                "sign in with your configured API key for MCP clients; it is not printed here "
                "(the loopback dashboard opens without sign-in)",
                file=sys.stderr,
            )
        else:
            print(
                "sign in with your configured API key (WEBLENS_API_KEYS or --token); it is not printed here",
                file=sys.stderr,
            )

    # Protection is always on unless "*" is an explicit opt-out; a blank
    # WEBLENS_ALLOWED_HOSTS falls back to loopback rather than disabling it.
    transport_security = _transport_security_settings(settings)
    host_allowlist = _http_route_host_allowlist(settings)

    service = WebLens(settings)
    # Stateful tools (Crawl2RAG, research chat) resolve a per-tenant SQLite
    # path from the authenticated identity. An unauthenticated public listener
    # has no identity, so keep those tools unavailable there.
    allow_stateful = loopback or bool(registry)
    if not allow_stateful:
        print(
            "stateful tools disabled: non-loopback listener without an API key",
            file=sys.stderr,
        )
    server = build_server(service, profile=profile, allow_stateful=allow_stateful)
    # build_server imports the MCP SDK, which configures logging via
    # ``logging.basicConfig`` on first use and resets the root level to INFO.
    # Apply the requested level after that so --log-level actually sticks.
    _configure_logging(log_level)
    app = server.streamable_http_app(
        stateless_http=not args.stateful,
        json_response=False,
        transport_security=transport_security,
        max_request_body_size=getattr(settings, "http_max_request_body_bytes", 1_048_576),
        host=host,
    )

    async def _health(request):
        accept = request.headers.get("accept", "")
        if "text/html" in accept and request.url.path == "/":
            from .demo import handle_demo_request

            return await handle_demo_request(request, service)
        return JSONResponse(
            {
                "status": "ok",
                "service": "weblens",
                "version": __version__,
                "mcp_endpoint": "/mcp",
            }
        )

    async def _readyz(request):
        payload, status = await _readiness_payload(service)
        return JSONResponse(payload, status_code=status)

    app.add_route("/", _health, methods=["GET"])
    app.add_route("/healthz", _health, methods=["GET"])
    app.add_route("/readyz", _readyz, methods=["GET"])
    app.add_route("/metrics", _metrics_response, methods=["GET"])

    # Opt-in watch surface for the headless browser. It has its own auth and
    # CSRF gate, so it can be mounted without reusing the MCP middleware.
    dashboard_mounted = _mount_browser_dashboard(app, settings, registry, service)
    if dashboard_mounted and not tray_requested:
        # Make the opt-in live activity view discoverable: the flag enabled it,
        # so say where it is and how to sign in without echoing any key value.
        from .tray import dashboard_url

        print(
            f"live activity dashboard: {dashboard_url(host, port)} (sign in with your API key)",
            file=sys.stderr,
        )
    if tray_requested and not dashboard_mounted:
        print(
            "--tray requires the live activity dashboard, but the browser runtime could not be composed",
            file=sys.stderr,
        )
        try:
            asyncio.run(service.close())
        except Exception:
            pass
        return 2

    # add_middleware inserts at the front and Starlette builds in reverse, so
    # the last added middleware is outermost. Auth must run before the limiter
    # so the limiter can key on the authenticated tenant rather than only an IP.
    # The body cap is added first (innermost) so 401/421/429 still win over 413.
    app.add_middleware(
        _RequestBodyLimit,
        max_bytes=getattr(settings, "http_max_request_body_bytes", 1_048_576),
    )
    app.add_middleware(
        _RateLimit,
        limit=settings.http_rate_limit_per_minute,
        tenant_limits=settings.tenant_rate_limit_map,
        trust_proxy_headers=settings.trust_proxy_headers,
    )
    # Added after _RateLimit and before _ApiKeyAuth, so the running order is
    # SecurityHeaders -> ApiKeyAuth -> HostAllowlist -> RateLimit -> app:
    # unauthenticated /mcp still gets 401 first, while every public route
    # (/healthz, /readyz, /metrics) now rejects a hostile Host with 421.
    if host_allowlist:
        app.add_middleware(_HostAllowlist, allowed_hosts=host_allowlist)
    if registry:
        app.add_middleware(
            _ApiKeyAuth,
            registry=registry,
            failure_limit=settings.http_auth_failure_limit_per_minute,
            trust_proxy_headers=settings.trust_proxy_headers,
        )
    app.add_middleware(_SecurityHeaders)

    async def run() -> None:
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=(args.log_level or settings.log_level).lower(),
            access_log=False,
            # Starlette's own trust decision lives in _ApiKeyAuth/_RateLimit
            # (driven by WEBLENS_TRUST_PROXY_HEADERS). Uvicorn's default
            # ProxyHeadersMiddleware trusts X-Forwarded-For from 127.0.0.1 and
            # rewrites scope["client"], which would silently defeat that
            # default-off setting.
            proxy_headers=False,
        )
        uv = uvicorn.Server(config)
        tray_handles: list[Any] = []
        if tray_requested:

            class _TrayServer(uvicorn.Server):  # type: ignore[misc, valid-type]
                """Bind the socket first, then add the tray icon.

                Starting the icon before ``serve()`` lets an eager click reach a
                port nothing is listening on yet (prewarm can take seconds), and
                shows a dead icon when the bind itself fails. ``startup`` runs
                only after the listener is created and before the accept loop.
                """

                async def startup(self, sockets: Any = None) -> None:
                    await super().startup(sockets=sockets)
                    handle = _start_serve_tray(settings, host, port, self)
                    if handle is not None:
                        tray_handles.append(handle)

            uv = _TrayServer(config)
        try:
            prewarm = getattr(service, "prewarm", None)
            if prewarm is not None:
                await prewarm()
            await uv.serve()
        finally:
            for handle in tray_handles:
                handle.stop()
            await service.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


async def _run_app(args: argparse.Namespace) -> int:
    service = WebLens()
    payload: dict[str, Any]
    try:
        if args.app_name == "crawl2rag":
            from .apps.crawl2rag import Crawl2RAG

            kb = Crawl2RAG(service)
            if args.action == "ingest":
                if not str(args.target or "").strip():
                    payload = {"status": "error", "msg": "crawl2rag ingest requires a URL target"}
                else:
                    payload = await kb.ingest(args.target, max_pages=args.max_pages)
            elif args.action == "query":
                if not str(args.target or "").strip():
                    payload = {"status": "error", "msg": "crawl2rag query requires a question"}
                else:
                    payload = await kb.query(args.target, top_k=args.top_k)
            else:
                payload = kb.stats()
        elif args.app_name == "company":
            from .apps.company import CompanyResearcher

            comp = CompanyResearcher(service)
            payload = await comp.research_company(args.company)
        elif args.app_name == "market":
            from .apps.market import MarketResearcher

            mkt = MarketResearcher(service)
            if getattr(args, "portfolio", None):
                payload = await mkt.analyze_portfolio(args.portfolio)
            else:
                payload = await mkt.analyze_asset(args.asset, question=args.question)
        elif args.app_name == "chat":
            from .apps.chat import ResearchChatSession

            chat = ResearchChatSession(service)
            payload = await chat.send_message(args.message)
        elif args.app_name == "research-chat":
            from .apps.research_chat import PersistentResearchChat

            pchat = PersistentResearchChat(service, session_id=getattr(args, "session_id", None))
            msg = await pchat.send_query(args.message)
            payload = {
                "status": getattr(msg, "status", "ok"),
                "job_status": pchat.job_status,
                "session_id": pchat.session_id,
                "role": msg.role,
                "content": msg.content,
                "citations": msg.citations,
                "subqueries": getattr(msg, "subqueries", []),
                "tokens_used": msg.tokens_used,
                "gaps": getattr(msg, "gaps", []),
                "conflicts": getattr(msg, "conflicts", []),
                "warnings": getattr(msg, "warnings", []),
            }
        elif args.app_name == "meeting":
            from .apps.meeting import MeetingPrepAgent

            mtg = MeetingPrepAgent(service)
            payload = await mtg.prepare_brief(args.title, args.attendee, company_or_org=args.company)
        elif args.app_name == "sheets":
            from .apps.sheets import SheetsEnricher

            col_specs = {}
            bad_cols = [c for c in args.col if "=" not in c or not c.split("=", 1)[0].strip()]
            if bad_cols:
                payload = {
                    "status": "error",
                    "msg": "each --col must use the format col_name=prompt",
                }
            else:
                for c in args.col:
                    k, v = c.split("=", 1)
                    col_specs[k.strip()] = v.strip()
                enricher = SheetsEnricher(service)
                payload = await enricher.process_csv(args.input_csv, args.output_csv, col_specs)
        elif args.app_name == "tutorial":
            from .apps.tutorial_101 import run_tutorial

            payload = await run_tutorial(service, step=getattr(args, "step", "all"))
        else:
            payload = {"status": "error", "msg": f"unknown app {args.app_name}"}
    finally:
        await service.close()
    _emit(payload, getattr(args, "pretty", False))
    return 1 if payload.get("status") == "error" else 0


async def _schema_report() -> dict[str, Any]:
    from .mcp_server import build_server

    service = WebLens()
    profiles_data = {}
    try:
        for prof in ("core", "research", "full"):
            server = build_server(service, profile=prof)
            tools = await server.list_tools()
            per: dict[str, int] = {}
            dumped: list[dict[str, Any]] = []
            for tool in tools:
                item = tool.model_dump(by_alias=True, exclude_none=True)
                dumped.append(item)
                per[tool.name] = count_tokens(json.dumps(item, separators=(",", ":"), ensure_ascii=False))
            total = count_json_tokens(dumped)
            profiles_data[prof] = {
                "tools": per,
                "tool_count": len(tools),
                "total_tokens": total,
                "within_budget": total <= 1000 if prof == "core" else True,
            }
    finally:
        await service.close()

    core_data = profiles_data["core"]
    return {
        "status": "ok",
        "profile": "core",
        "tools": core_data["tools"],
        "total_tokens": core_data["total_tokens"],
        "tokenizer": "cl100k_base",
        "budget": 1000,
        "within_budget": core_data["within_budget"],
        "profiles": profiles_data,
    }


def _run_skills_command(args: argparse.Namespace) -> int:
    """List the built-in skill catalog or print one skill as plain text."""
    from .skills import list_skills, render_skill, skill_by_name, skill_catalog

    name = getattr(args, "name", None)
    if name:
        skill = skill_by_name(name)
        if skill is None:
            names = ", ".join(item.name for item in list_skills())
            print(f"unknown skill {name!r}; available: {names}", file=sys.stderr)
            return 2
        if getattr(args, "as_json", False):
            _emit(skill.to_dict(), bool(getattr(args, "pretty", False)))
        else:
            print(render_skill(skill), end="")
        return 0
    category = getattr(args, "category", None)
    skills = list_skills(category)
    if not skills:
        print(f"no skills in category {category!r}", file=sys.stderr)
        return 2
    if getattr(args, "as_json", False):
        _emit(skill_catalog(category), bool(getattr(args, "pretty", False)))
        return 0
    for skill in skills:
        print(f"{skill.name}  [{skill.category}]  {skill.description}")
    return 0


def _run_setup(args: argparse.Namespace) -> int:
    """Install Playwright + Chromium so ``weblens agent`` works out of the box."""
    import importlib
    import importlib.util
    import subprocess

    steps: list[dict[str, Any]] = []
    if importlib.util.find_spec("playwright") is None:
        installed = subprocess.run(
            [sys.executable, "-m", "pip", "install", "playwright>=1.49,<2"],
            capture_output=True,
            text=True,
            check=False,
        )
        steps.append(
            {
                "step": "pip install playwright",
                "ok": installed.returncode == 0,
                "detail": (installed.stderr or installed.stdout or "").strip()[-500:],
            }
        )
        importlib.invalidate_caches()
        if installed.returncode != 0:
            payload = {
                "status": "error",
                "ok": False,
                "err": "install_failed",
                "steps": steps,
                "hint": "install the browser extra manually: pip install 'ai-native-browser[browser]'",
            }
            _emit(payload, bool(getattr(args, "pretty", False)))
            return 1
    browsers = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        capture_output=True,
        text=True,
        check=False,
    )
    steps.append(
        {
            "step": "playwright install chromium",
            "ok": browsers.returncode == 0,
            "detail": (browsers.stderr or browsers.stdout or "").strip()[-500:],
        }
    )

    async def _check() -> dict[str, Any]:
        from .browser.readiness import chromium_available, playwright_installed

        return {
            "playwright_installed": playwright_installed(),
            "chromium_available": chromium_available(),
        }

    check = asyncio.run(_check())
    ok = bool(check["playwright_installed"] and check["chromium_available"] and all(s["ok"] for s in steps))
    payload = {
        "status": "ok" if ok else "error",
        "ok": ok,
        **check,
        "steps": steps,
        "next": (
            "run: weblens tray   (dashboard + full browser MCP tools)  |  "
            "set WEBLENS_LLM_BASE_URL / WEBLENS_LLM_MODEL and run: weblens agent \"goal\" --url https://example.com"
        ),
    }
    _emit(payload, bool(getattr(args, "pretty", False)))
    return 0 if ok else 1


_AGENT_APPROVAL_GUIDE = (
    "this run needs a human approval before it can continue. Re-run in an interactive "
    "terminal to approve the exact prepared action there, or use the MCP "
    "browser_agent_run tool and approve it from the `weblens tray` dashboard."
)
_AGENT_MAX_INTERACTIVE_APPROVALS = 50


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


def _terminal_text(value: Any, limit: int) -> str:
    """Collapse untrusted text to one printable, bounded terminal line.

    A page can steer what the model puts in ``description`` or ``node``; ANSI
    escapes or newlines must never reach the operator's terminal raw.
    """
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _ask_approval(ticket: dict[str, Any], reason: str) -> bool:
    kind = _terminal_text(ticket.get("kind") or "action", 40)
    node = _terminal_text(ticket.get("node") or "(page)", 120)
    remaining = ""
    expiry = ticket.get("expiry")
    if isinstance(expiry, (int, float)):
        left = int(expiry - time.time())
        remaining = (
            (f", expires in {left}s" if left <= 86_400 else "") if left > 0 else ", already expiring"
        )
    print(f"approval required: {kind} on {node!r}{remaining}", file=sys.stderr)
    if reason:
        print(f"model reason: {_terminal_text(reason, 200)}", file=sys.stderr)
    try:
        answer = input("Approve and execute this exact action? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print("", file=sys.stderr)
        return False
    return answer.strip().lower() in {"y", "yes"}


async def _run_agent(args: argparse.Namespace) -> int:
    """Run one goal with a local/OpenAI-compatible model driving the browser.

    This is the goal-in / evidence-out path over ``run_decision_loop``. The
    model only proposes steps; approval, verification, allowlist, egress and
    challenge rules in the runtime still apply. The browser is enabled for this
    process only - nothing is written to ``.env``.

    An approval-gated step (click, submit, sensitive typing) stops the loop with
    a ticket. On an interactive terminal the operator is asked before that
    exact prepared action is dispatched; the same session is then resumed so
    the model can finish the goal. Without a TTY the run stops with guidance
    instead of leaving a ticket no live process can honour.
    """
    from .browser.agent import provider_environment, run_agent_goal
    from .browser.runtime import BrowserRuntime

    if not provider_environment()["configured"]:
        print(
            "LLM endpoint is not configured: set WEBLENS_LLM_BASE_URL "
            "(for example http://127.0.0.1:11434/v1 for Ollama) and WEBLENS_LLM_MODEL; "
            "set WEBLENS_LLM_API_KEY only for hosted endpoints",
            file=sys.stderr,
        )
        return 2
    try:
        settings = Settings().model_copy(update={"browser_agent_enabled": True})
    except ValidationError as exc:
        print(f"invalid configuration: {_format_validation_error(exc)}", file=sys.stderr)
        return 2
    runtime = BrowserRuntime(settings)
    try:
        payload = await run_agent_goal(
            runtime,
            "default",
            args.goal,
            url=getattr(args, "url", None),
            allowed_domains=getattr(args, "domain", None),
            max_decisions=getattr(args, "max_decisions", None),
            close_on_finish=True,
            review_acknowledged=bool(getattr(args, "review_acknowledged", False)),
        )
        approvals = 0
        while payload.get("status") == "awaiting_approval" and approvals < _AGENT_MAX_INTERACTIVE_APPROVALS:
            result = payload.get("result")
            result = result if isinstance(result, dict) else {}
            raw_ticket = result.get("awaiting_approval")
            ticket = raw_ticket if isinstance(raw_ticket, dict) else {}
            steps = result.get("steps")
            reason = ""
            if isinstance(steps, list) and steps and isinstance(steps[-1], dict):
                reason = str(steps[-1].get("description") or "")
            if not ticket or not _stdin_is_tty():
                print(_AGENT_APPROVAL_GUIDE, file=sys.stderr)
                break
            if not _ask_approval(ticket, reason):
                print("approval declined; the run stopped before dispatching the action", file=sys.stderr)
                break
            session_id = str(payload.get("session_id") or "")
            lease = str(payload.get("lease") or "")
            try:
                await runtime.execute_action(
                    "default",
                    session_id,
                    lease,
                    approval_id=str(ticket.get("approval_id") or ""),
                    action_hash=str(ticket.get("action_hash") or ""),
                )
            except Exception as exc:
                print(
                    "approved action was not executed: "
                    + _terminal_text(f"{type(exc).__name__}: {exc}", 300),
                    file=sys.stderr,
                )
                break
            approvals += 1
            payload = await run_agent_goal(
                runtime,
                "default",
                args.goal,
                allowed_domains=getattr(args, "domain", None),
                session_id=session_id,
                lease=lease,
                max_decisions=getattr(args, "max_decisions", None),
                close_on_finish=True,
                review_acknowledged=bool(getattr(args, "review_acknowledged", False)),
            )
    finally:
        await runtime.shutdown()
    _emit(payload, bool(getattr(args, "pretty", False)))
    status = payload.get("status")
    if status == "ok":
        return 0
    error = payload.get("error")
    if error:
        print(str(error), file=sys.stderr)
    return 1


async def _run_page(args: argparse.Namespace) -> int:
    """One-shot ``weblens page URL`` read through the governed browser runtime."""
    from pathlib import Path

    from .browser.runtime import BrowserRuntime
    from .errors import WebLensError

    updates: dict[str, Any] = {"browser_agent_enabled": True}
    if getattr(args, "backend", None):
        updates["browser_backend"] = args.backend
    if getattr(args, "cdp_url", None):
        updates["browser_cdp_url"] = args.cdp_url
    try:
        settings = Settings().model_copy(update=updates)
    except ValidationError as exc:
        print(f"invalid configuration: {_format_validation_error(exc)}", file=sys.stderr)
        return 2
    if not settings.allow_browser:
        print("browsing is disabled: set WEBLENS_ALLOW_BROWSER=true to use 'weblens page'", file=sys.stderr)
        return 2
    expression = getattr(args, "expression", None)
    if expression is not None:
        if not settings.browser_evaluate_enabled:
            print(
                "evaluate is disabled: set WEBLENS_BROWSER_EVALUATE_ENABLED=true to allow --eval",
                file=sys.stderr,
            )
            return 2
        if not expression.strip():
            print("--eval needs a non-empty JavaScript expression", file=sys.stderr)
            return 2
        if len(expression) > 4000:
            print("--eval expression is limited to 4000 characters", file=sys.stderr)
            return 2

    tenant = "cli"
    runtime = BrowserRuntime(settings)
    try:
        try:
            created = await runtime.create_session(tenant, args.domain)
        except WebLensError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        sid = str(created["session_id"])
        lease = str(created["lease"])
        try:
            obs = await runtime.navigate(tenant, sid, lease, args.url)
            max_chars = getattr(args, "max_chars", None)
            view = str(getattr(args, "view", "text") or "text")
            payload: dict[str, Any] = {
                "status": "blocked" if obs.challenge else "ok",
                "url": obs.url,
                "title": obs.title,
                "challenge": bool(obs.challenge),
                "challenge_vendor": str(getattr(obs, "challenge_vendor", "") or ""),
                "rendered": bool(getattr(obs, "rendered", True)),
                "warnings": list(getattr(obs, "warnings", ()) or ()),
                "engine": str(created.get("engine", "")),
                "backend": settings.browser_backend,
                "view": view,
            }
            if obs.challenge:
                payload["detail"] = (
                    "the site returned a bot challenge; WebLens reports it and never solves or bypasses it"
                )
            elif view == "text":
                payload["text"] = obs.text
                payload["next_offset"] = getattr(obs, "next_offset", None)
            elif view == "observe":
                payload.update(obs.to_dict())
            elif view == "html":
                selector = getattr(args, "selector", None)
                payload["document"] = await runtime.html(
                    tenant, sid, lease, max_chars=max_chars or 20000, selector=selector
                )
            elif view == "links":
                limit = getattr(args, "limit", None) or 100
                selector = getattr(args, "selector", None)
                payload["document"] = await runtime.links(
                    tenant, sid, lease, limit=max(1, min(int(limit), 500)), selector=selector
                )
            elif view == "metadata":
                payload["document"] = await runtime.metadata(tenant, sid, lease)
            elif view == "tables":
                selector = getattr(args, "selector", None)
                table_format = str(getattr(args, "table_format", None) or "json")
                payload["document"] = await runtime.tables(
                    tenant, sid, lease, selector=selector, format=table_format
                )
            elif view == "markdown":
                from .browser.markdown import MAX_OUTPUT_CHARS

                budget = max_chars or 20000
                payload["document"] = await runtime.markdown(
                    tenant,
                    sid,
                    lease,
                    selector=getattr(args, "selector", None),
                    main_only=bool(getattr(args, "main_only", False)),
                    links=not bool(getattr(args, "no_links", False)),
                    images=not bool(getattr(args, "no_images", False)),
                    max_chars=max(100, min(int(budget), MAX_OUTPUT_CHARS)),
                )
            elif view == "forms":
                payload["document"] = await runtime.forms(tenant, sid, lease)
            elif view == "tree":
                payload["document"] = await runtime.tree(tenant, sid, lease, max_chars=max_chars or 6000)
            elif view == "structured-data":
                payload["document"] = await runtime.structured_data(tenant, sid, lease)
            elif view == "cookies":
                payload["document"] = await runtime.cookies(tenant, sid, lease)
            if expression is not None and not obs.challenge:
                outcome = await runtime.act(
                    tenant, sid, lease, "evaluate", value=expression, allow_mutation=True
                )
                if outcome.get("status") == "waiting_approval":
                    prepared = outcome.get("prepared") or {}
                    result = await runtime.execute_action(
                        tenant,
                        sid,
                        lease,
                        approval_id=prepared.get("approval_id"),
                        action_hash=str(prepared.get("action_hash", "")),
                    )
                    payload["eval"] = result.to_dict()
                else:
                    payload["eval"] = outcome.get("result") or outcome
            if getattr(args, "screenshot", None) and not obs.challenge:
                data = await runtime.screenshot(tenant, sid, lease)
                if data is None:
                    payload.setdefault("warnings", []).append(
                        "screenshot unsupported: the active engine has no renderer"
                    )
                    payload["screenshot"] = {"status": "unsupported"}
                else:
                    target = Path(args.screenshot)
                    await asyncio.to_thread(target.write_bytes, data)
                    payload["screenshot"] = {
                        "status": "ok",
                        "path": str(target),
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
            if getattr(args, "pdf", None) and not obs.challenge:
                data = await runtime.pdf(tenant, sid, lease)
                if data is None:
                    payload.setdefault("warnings", []).append(
                        "pdf unsupported: the active engine has no PDF renderer"
                    )
                    payload["pdf"] = {"status": "unsupported"}
                else:
                    target = Path(args.pdf)
                    target.write_bytes(data)
                    payload["pdf"] = {
                        "status": "ok",
                        "path": str(target),
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
        except WebLensError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        finally:
            try:
                await runtime.close(tenant, sid, lease)
            except Exception:
                pass
    finally:
        await runtime.shutdown()
    _emit(payload, bool(getattr(args, "pretty", False)))
    return 0 if payload.get("status") == "ok" else 1


def _serve_tray_quickstart(args: argparse.Namespace) -> int:
    """Translate ``weblens tray`` into the serve HTTP + tray path."""
    serve_args = argparse.Namespace(
        command="serve",
        profile="full",
        http=True,
        tray=True,
        tray_quickstart=True,
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        token=getattr(args, "token", None),
        stateful=getattr(args, "stateful", False),
        allow_insecure=getattr(args, "allow_insecure", False),
        log_level=getattr(args, "log_level", None),
    )
    return _serve_http(serve_args)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="weblens",
        description="Local-first web intelligence for AI agents (MCP).",
    )
    p.add_argument("--version", action="version", version=f"weblens {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the MCP server (stdio by default)")
    s.add_argument(
        "--profile",
        choices=["core", "research", "full"],
        default=None,
        help="tool profile (default: WEBLENS_MCP_PROFILE or core)",
    )
    s.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    s.add_argument("--host", default=None, help="bind address (default: WEBLENS_HTTP_HOST or 127.0.0.1)")
    s.add_argument("--port", type=int, default=None, help="TCP port (default: WEBLENS_HTTP_PORT or 8765)")
    s.add_argument("--token", default=None, help="bearer token for HTTP")
    s.add_argument(
        "--stateful",
        action="store_true",
        help="keep MCP sessions for legacy HTTP clients that require Mcp-Session-Id",
    )
    s.add_argument("--allow-insecure", action="store_true", help="allow non-loopback without a token")
    s.add_argument(
        "--tray",
        action="store_true",
        help="(Windows, with --http) show a system-tray icon that opens the live activity dashboard",
    )
    s.add_argument("--log-level", default=None)

    tr = sub.add_parser(
        "tray",
        help="(Windows) one command: tray icon + live activity dashboard + full browser MCP tools",
        description=(
            "Start the HTTP server with the live activity dashboard and browser tools enabled, then add "
            "a system-tray icon. Uses --token or WEBLENS_API_KEYS when configured; otherwise generates a "
            "one-time key and prints it once to stderr. Defaults the MCP profile to full."
        ),
    )
    tr.add_argument("--host", default=None, help="bind address (default: WEBLENS_HTTP_HOST or 127.0.0.1)")
    tr.add_argument("--port", type=int, default=None, help="TCP port (default: WEBLENS_HTTP_PORT or 8765)")
    tr.add_argument(
        "--token",
        default=None,
        help="API key for dashboard sign-in and MCP bearer auth (default: WEBLENS_API_KEYS or a generated key)",
    )
    tr.add_argument(
        "--stateful",
        action="store_true",
        help="keep MCP sessions for legacy HTTP clients that require Mcp-Session-Id",
    )
    tr.add_argument("--allow-insecure", action="store_true", help="allow non-loopback without a token")
    tr.add_argument("--log-level", default=None)

    sk = sub.add_parser("skills", help="list or print the built-in agent skills for local LLMs")
    sk.add_argument("name", nargs="?", default=None, help="skill name to print in full")
    sk.add_argument("--category", choices=["research", "browser"], default=None)
    sk.add_argument("--json", action="store_true", dest="as_json", help="machine-readable output")
    sk.add_argument("--pretty", action="store_true")

    ag = sub.add_parser(
        "agent",
        help="run one goal with a local/OpenAI-compatible LLM driving the governed browser",
        description=(
            "Run a bounded goal -> plan -> act loop. The model configured by WEBLENS_LLM_BASE_URL, "
            "WEBLENS_LLM_MODEL and optional WEBLENS_LLM_API_KEY only proposes each step; approval, "
            "verification, allowlist, egress and challenge-stop rules in the browser runtime still "
            "apply. In an interactive terminal a click, submit or sensitive typing pauses and asks "
            "before the exact prepared action is executed, then resumes the same session. Enables "
            "the browser for this run only; nothing is written to .env."
        ),
    )
    ag.add_argument("goal", help="what the run should achieve")
    ag.add_argument("--url", default=None, help="starting URL (optional; the model may also navigate)")
    ag.add_argument(
        "--domain",
        action="append",
        default=None,
        help="allowed domain for the session (repeatable; default any public host)",
    )
    ag.add_argument("--max-decisions", type=int, default=None, help="decision cap for this run")
    ag.add_argument(
        "--review-acknowledged",
        action="store_true",
        help="confirm you reviewed uncertain effects/interrupted jobs in the recovery report",
    )
    ag.add_argument("--pretty", action="store_true")

    q = sub.add_parser("search", help="search the live web")
    q.add_argument("query")
    q.add_argument("-k", "--max-results", type=int, default=5)
    q.add_argument("--freshness", choices=["day", "week", "month", "year"], default=None)
    q.add_argument("--domain", action="append", default=None)
    q.add_argument("--exclude-domain", action="append", default=None)
    q.add_argument("--max-tokens", type=int, default=None)
    q.add_argument("--pretty", action="store_true")

    e = sub.add_parser("extract", help="extract passages from one URL")
    e.add_argument("url")
    e.add_argument("-q", "--query", default=None)
    e.add_argument("--max-tokens", type=int, default=None)
    e.add_argument("--full", action="store_true")
    e.add_argument("--pretty", action="store_true")

    c = sub.add_parser("crawl", help="map or crawl a site")
    c.add_argument("url")
    c.add_argument("--mode", choices=["map", "crawl"], default="map")
    c.add_argument("--max-pages", type=int, default=10)
    c.add_argument("--max-depth", type=int, default=2)
    c.add_argument("-q", "--query", default=None)
    c.add_argument("--max-tokens", type=int, default=None)
    c.add_argument("--pretty", action="store_true")

    r = sub.add_parser("research", help="collect verbatim evidence from several sources")
    r.add_argument("query")
    r.add_argument("--max-tokens", type=int, default=None)
    r.add_argument("--pretty", action="store_true")

    sy = sub.add_parser(
        "synthesize",
        help="test hypotheses and resolve contradictions from verbatim evidence",
    )
    sy.add_argument("query")
    sy.add_argument("--max-tokens", type=int, default=None)
    sy.add_argument("--max-hops", type=int, choices=[1, 2, 3], default=2)
    sy.add_argument("--pretty", action="store_true")

    d = sub.add_parser("doctor", help="show configuration, provider and cache status")
    d.add_argument("--live", action="store_true", help="run one live search")
    d.add_argument("--pretty", action="store_true")

    su = sub.add_parser(
        "setup",
        help="install the Playwright package and Chromium, then verify browser readiness",
        description=(
            "One-command browser setup: installs the optional Playwright dependency if absent, "
            "downloads Playwright's Chromium build, and reports whether the governed browser can launch."
        ),
    )
    su.add_argument("--pretty", action="store_true")

    ca = sub.add_parser("cache", help="inspect or purge the local WebLens cache")
    cs = ca.add_subparsers(dest="cache_command", required=True)
    cst = cs.add_parser("stats", help="show cache size and hit counters")
    cst.add_argument("--pretty", action="store_true")
    cpu = cs.add_parser("purge", help="delete expired cache entries")
    cpu.add_argument(
        "--all",
        action="store_true",
        help="delete all entries, not only expired ones",
    )
    cpu.add_argument("--pretty", action="store_true")

    t = sub.add_parser("tokens", help="measure tools/list schema tokens")
    t.add_argument("--pretty", action="store_true")

    ap = sub.add_parser("app", help="execute a WebLens application")
    ap_sub = ap.add_subparsers(dest="app_name", required=True)

    # crawl2rag
    a_c2r = ap_sub.add_parser("crawl2rag", help="query or ingest into a local knowledge base")
    a_c2r.add_argument("action", choices=["ingest", "query", "stats"])
    a_c2r.add_argument("target", nargs="?", default="", help="URL to ingest or question to query (unused by stats)")
    a_c2r.add_argument("--max-pages", type=int, default=10)
    a_c2r.add_argument("--top-k", type=int, default=5)
    a_c2r.add_argument("--pretty", action="store_true")

    # company
    a_comp = ap_sub.add_parser("company", help="research a company profile")
    a_comp.add_argument("company", help="company name or domain")
    a_comp.add_argument("--pretty", action="store_true")

    # market
    a_mkt = ap_sub.add_parser("market", help="research asset filings and disclosures")
    a_mkt.add_argument("asset", nargs="?", default="", help="ticker or company name")
    a_mkt.add_argument("-q", "--question", default=None)
    a_mkt.add_argument("-p", "--portfolio", action="append", help="stock ticker for portfolio analysis")
    a_mkt.add_argument("--pretty", action="store_true")

    # chat
    a_chat = ap_sub.add_parser("chat", help="send a turn to the conversational research agent")
    a_chat.add_argument("message", help="user message")
    a_chat.add_argument("--pretty", action="store_true")

    # research-chat
    a_rc = ap_sub.add_parser("research-chat", help="send inquiry to persistent research chat session")
    a_rc.add_argument("message", help="user inquiry")
    a_rc.add_argument("--session-id", default=None, help="session id for multi-turn continuity")
    a_rc.add_argument("--pretty", action="store_true")

    # meeting
    a_mtg = ap_sub.add_parser("meeting", help="prepare a cited pre-meeting brief")
    a_mtg.add_argument("title", help="meeting title")
    a_mtg.add_argument("-a", "--attendee", action="append", required=True, help="attendee name")
    a_mtg.add_argument("-c", "--company", default=None, help="company name")
    a_mtg.add_argument("--pretty", action="store_true")

    # sheets
    a_sht = ap_sub.add_parser("sheets", help="enrich a CSV table with web evidence")
    a_sht.add_argument("input_csv", help="input CSV path")
    a_sht.add_argument("output_csv", help="output CSV path")
    a_sht.add_argument("--col", action="append", required=True, help="spec in format col_name=prompt")
    a_sht.add_argument("--pretty", action="store_true")

    # tutorial
    a_tut = ap_sub.add_parser("tutorial", help="run WebLens 101 tutorial walkthrough")
    a_tut.add_argument("--step", default="all", help="step to run")
    a_tut.add_argument("--pretty", action="store_true")

    pg = sub.add_parser(
        "page",
        help="fetch one URL with the governed browser and print a bounded view",
        description=(
            "One-shot page read: opens the URL in an isolated governed session (same allowlist, SSRF, "
            "adblock and challenge rules as the MCP tools), prints one view and exits. "
            "Never solves or bypasses bot challenges."
        ),
    )
    pg.add_argument("url", help="http(s) URL to open")
    pg.add_argument(
        "--view",
        choices=[
            "text",
            "observe",
            "markdown",
            "html",
            "links",
            "metadata",
            "tables",
            "forms",
            "tree",
            "structured-data",
            "cookies",
        ],
        default="text",
        help="which bounded view to print (default: text)",
    )
    pg.add_argument(
        "--selector",
        default=None,
        help="CSS selector scoping html/links/tables/markdown views to one subtree (max 300 chars)",
    )
    pg.add_argument(
        "--main-only",
        action="store_true",
        help="markdown view: heuristically keep the main content block when one stands out",
    )
    pg.add_argument("--no-links", action="store_true", help="markdown view: omit Markdown links")
    pg.add_argument("--no-images", action="store_true", help="markdown view: omit Markdown images")
    pg.add_argument(
        "--table-format",
        choices=["json", "csv"],
        default="json",
        help="tables view: json (default) or csv (adds CSV text)",
    )
    pg.add_argument(
        "--backend",
        choices=["chromium", "native", "cdp", "devtools"],
        default=None,
        help="browser engine (default: WEBLENS_BROWSER_BACKEND or chromium)",
    )
    pg.add_argument(
        "--cdp-url",
        default=None,
        help="loopback CDP endpoint used with --backend cdp (default: WEBLENS_BROWSER_CDP_URL)",
    )
    pg.add_argument(
        "--domain",
        action="append",
        default=None,
        help="allowed domain for the session (repeatable; default any public host)",
    )
    pg.add_argument(
        "--max-chars", type=int, default=None, help="character budget for text/markdown/html/tree views"
    )
    pg.add_argument("--limit", type=int, default=None, help="maximum links returned by --view links (1-500)")
    pg.add_argument(
        "--eval",
        dest="expression",
        default=None,
        help=(
            "evaluate a JavaScript expression after load; needs WEBLENS_BROWSER_EVALUATE_ENABLED=true and "
            "a JS-capable engine. Passing the flag is the explicit approval for this run"
        ),
    )
    pg.add_argument(
        "--screenshot",
        default=None,
        metavar="PATH",
        help="save a PNG screenshot to PATH (chromium/cdp/devtools engines only)",
    )
    pg.add_argument(
        "--pdf",
        default=None,
        metavar="PATH",
        help="save a PDF of the page to PATH (chromium/cdp/devtools engines only)",
    )
    pg.add_argument("--pretty", action="store_true")

    return p


def _expand_allowed_hosts(hosts: list[str]) -> list[str]:
    """Expand bare host entries so they also match any port.

    The MCP transport matches the Host header EXACTLY, or against an explicit
    "host:*" pattern. A bare entry such as "127.0.0.1" therefore never matches
    the real header "127.0.0.1:8765", so the documented default rejected every
    legitimate client with 421. Operators then "fixed" it with "*", which turns
    DNS-rebinding protection off entirely. Expanding each entry to also allow
    any port keeps the protection on and makes the default usable as written.
    """
    expanded: list[str] = []
    for host in hosts:
        expanded.append(host)
        # Already port-scoped, already a wildcard, or an IPv6 literal in brackets.
        if host.endswith(":*") or host == "*":
            continue
        expanded.append(f"{host}:*")
        # Also accept the bracket-less IPv6 spelling clients sometimes send.
        if host.startswith("[") and host.endswith("]"):
            expanded.append(f"{host[1:-1]}:*")

    # De-duplicate while preserving order.
    seen: set[str] = set()
    allowed_hosts: list[str] = []
    for host in expanded:
        if host not in seen:
            seen.add(host)
            allowed_hosts.append(host)
    return allowed_hosts


def _configured_hosts(settings) -> list[str]:
    """Allowed host entries, defaulting to loopback when the setting is blank."""

    prop = getattr(settings, "mcp_host_allowlist", None)
    if isinstance(prop, (list, tuple)) and prop:
        return [str(h).strip() for h in prop if str(h).strip()]
    raw = getattr(settings, "allowed_hosts", "") or ""
    hosts = [h.strip() for h in str(raw).split(",") if h.strip()]
    return hosts or list(_DEFAULT_ALLOWED_HOSTS)


def _configured_origins(settings) -> list[str]:
    prop = getattr(settings, "origin_allowlist", None)
    if isinstance(prop, (list, tuple)):
        return [str(o).strip() for o in prop if str(o).strip()]
    raw = getattr(settings, "allowed_origins", "") or ""
    return [o.strip() for o in str(raw).split(",") if o.strip()]


def _http_route_host_allowlist(settings: Settings) -> list[str] | None:
    """Host patterns accepted on the non-MCP HTTP routes.

    ``/healthz``, ``/readyz``, ``/metrics`` and ``/`` bypass the MCP transport,
    which is the only place ``Host`` used to be validated. Return the same
    expanded exact/``host:*`` list for those routes, or ``None`` when no
    restriction applies (the explicit ``*`` escape hatch). A blank setting is
    treated as loopback-only, never as "no restriction".
    """
    hosts = _configured_hosts(settings)
    if "*" in hosts:
        return None
    return _expand_allowed_hosts(hosts)


def _transport_security_settings(settings: Settings):
    """Build MCP TransportSecuritySettings from configured allowed hosts/origins."""
    hosts = _configured_hosts(settings)
    origins = _configured_origins(settings)

    from mcp.server.transport_security import TransportSecuritySettings

    if "*" in hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
            allowed_hosts=["*"],
            allowed_origins=["*"],
        )

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_expand_allowed_hosts(hosts),
        allowed_origins=origins,
    )


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "serve":
            if getattr(args, "tray", False) and not getattr(args, "http", False):
                print("--tray requires --http so the live activity dashboard is reachable", file=sys.stderr)
                return 2
            if args.http:
                return _serve_http(args)
            asyncio.run(_serve_stdio(args))
            return 0
        if args.command == "tray":
            return _serve_tray_quickstart(args)
        if args.command == "skills":
            return _run_skills_command(args)
        if args.command == "agent":
            return asyncio.run(_run_agent(args))
        if args.command == "page":
            return asyncio.run(_run_page(args))
        if args.command == "setup":
            return _run_setup(args)
        if args.command == "cache":
            return asyncio.run(_run_cache(args))
        if args.command == "tokens":
            report = asyncio.run(_schema_report())
            _emit(report, args.pretty)
            return 0 if report.get("within_budget", True) else 1
        if args.command == "app":
            return asyncio.run(_run_app(args))
        return asyncio.run(_run_command(args))
    except ValidationError as exc:
        print(f"invalid configuration: {_format_validation_error(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
