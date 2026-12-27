"""Bounded, SSRF-safe HTTP fetching with streaming size caps and redirect checks.

The managed path uses ``HeaderRotator``, ``ProxyChain``, ``HostRateLimiter``,
``CircuitBreaker``, ``BackoffPolicy``, ``AdaptiveLimiter`` and
``TelemetryCollector`` to make the fetcher resilient and observable without
changing the public ``SafeFetcher.fetch`` signature.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from ..cache import Cache, cache_key
from ..config import Settings
from ..errors import CaptchaError, ErrCode, FetchError
from ..tenancy import current_tenant, validate_tenant
from ..urls import decode_bing_redirect, host_of, normalize_url
from .captcha import BlockType, BotBlockDetector, SolverRegistry
from .fingerprint import impersonate_transport
from .headers import HeaderRotator
from .proxy import ProxyChain, ProxyDescriptor
from .ratelimit import AdaptiveLimiter, BackoffPolicy, CircuitBreaker, HostRateLimiter
from .ssrf import DestinationPolicy, SafeNetworkBackend
from .telemetry import Outcome, RequestSpan, TelemetryCollector

REDIRECT_CODES = {301, 302, 303, 307, 308}
RETRY_CODES = {429, 502, 503, 504}

log = logging.getLogger(__name__)


def _stale_eligible(fetch_err: FetchError) -> bool:
    """Only transient failures may be answered from the stale cache.

    A 404/403 or a blocked/too-large response is a real answer, not a network
    accident, so it must not be masked by old content.
    """
    return fetch_err.code == ErrCode.TIMEOUT or fetch_err.retryable


def _mark_stale(resp: FetchResponse, created: float) -> FetchResponse:
    resp.stale = True
    resp.from_cache = True
    resp.stale_age_s = max(0.0, time.time() - created)
    return resp


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _charset(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        k, _, v = part.strip().partition("=")
        if k.lower() == "charset" and v:
            return v.strip("\"'")
    return "utf-8"


def _decode(body: bytes, content_type: str) -> str:
    enc = _charset(content_type)
    try:
        return body.decode(enc, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def _content_decodable(encoding: str) -> bool:
    """Whether httpx transparently decodes this Content-Encoding.

    httpx raises nothing for an encoding it has no decoder for in the installed
    environment; its byte iterator yields the raw compressed body instead. A
    parser then silently sees binary garbage. Callers must check this before
    trusting a body.
    """
    codings = [part.strip().lower() for part in encoding.split(",") if part.strip()]
    if not codings:
        return True
    for coding in codings:
        if coding in {"identity", "gzip", "x-gzip", "deflate"}:
            continue
        if coding == "br":
            from .headers import _brotli_available

            if _brotli_available():
                continue
        return False
    return True


def _auth_fingerprint(headers: dict[str, str] | None) -> str:
    if not headers:
        return ""
    fingerprints = []
    for name in ("authorization", "cookie"):
        for key, value in headers.items():
            if key.lower() == name:
                fingerprints.append(f"{name}:{value}")
                break
    return hashlib.sha256("\n".join(fingerprints).encode("utf-8")).hexdigest() if fingerprints else ""


def _cache_control(headers: dict[str, str]) -> set[str]:
    return {
        directive.split("=", 1)[0].strip().lower()
        for key, value in headers.items()
        if key.lower() == "cache-control"
        for directive in value.split(",")
    }


def _cacheable_response(headers: dict[str, str]) -> bool:
    directives = _cache_control(headers)
    vary = next((value for key, value in headers.items() if key.lower() == "vary"), "")
    # Avoid retaining entries whose representation depends on dimensions absent
    # from the cache key. Accept-Encoding is normalized by the HTTP transport.
    unsupported_vary = any(item.strip().lower() not in {"", "accept-encoding"} for item in vary.split(","))
    has_cookies = any(key.lower() == "set-cookie" for key in headers)
    return not directives.intersection({"private", "no-store", "no-cache"}) and not unsupported_vary and not has_cookies


# Header names that carry caller credentials and must never cross an origin
# boundary on a redirect. Search-provider API keys travel in these.
_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-subscription-token",
        "x-api-key",
        "api-key",
        "cookie",
    }
)


def _origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) with default ports resolved, or None if unparseable."""
    try:
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return scheme, host, port
    except (ValueError, AttributeError):
        return None


def _same_origin(a: str, b: str) -> bool:
    """True only when both URLs share scheme, host and port."""
    oa, ob = _origin_of(a), _origin_of(b)
    return oa is not None and oa == ob


def _strip_credentials(headers: dict[str, str]) -> dict[str, str]:
    """Return a copy of ``headers`` without credential-bearing entries."""
    return {k: v for k, v in headers.items() if k.lower() not in _CREDENTIAL_HEADERS}


# Query parameters that routinely carry API keys. Providers such as Stack
# Exchange put their key in the URL, so the URL itself must be redacted before it
# is written to the on-disk cache or interpolated into an error message.
_SECRET_QUERY_PARAMS = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "access_token",
        "token",
        "secret",
        "client_secret",
        "password",
        "auth",
        "sig",
        "signature",
        # Browser URLs routinely carry a session identifier in the query
        # string after a login or OAuth callback. It is a bearer credential in
        # everything but name, so it is redacted on the same rule as a token.
        "session",
        "session_id",
        "sessionid",
        "sid",
    }
)


def _redact_param_string(text: str) -> tuple[str, bool]:
    """Redact secret-looking parameter values in a query or fragment string."""
    if not text:
        return text, False
    try:
        pairs = parse_qsl(text, keep_blank_values=True)
    except ValueError:
        return text, False
    if not any(k.lower() in _SECRET_QUERY_PARAMS for k, _ in pairs):
        return text, False
    redacted = [(k, "REDACTED" if k.lower() in _SECRET_QUERY_PARAMS else v) for k, v in pairs]
    return urlencode(redacted), True


def redact_url(url: str) -> str:
    """Return ``url`` with secret-looking query/fragment values replaced.

    Used anywhere a URL can be persisted or surfaced (cache metadata, error text,
    logs). OAuth implicit-flow callbacks carry ``#access_token=...`` in the
    fragment, so the fragment is held to the same rule as the query. Failure to
    parse leaves the URL untouched rather than raising, because redaction must
    never break a fetch.
    """
    try:
        parsed = urlsplit(url)
    except (ValueError, AttributeError):
        return url
    query, query_changed = _redact_param_string(parsed.query)
    fragment, fragment_changed = _redact_param_string(parsed.fragment)
    netloc = parsed.netloc
    netloc_changed = False
    # ``http://user:password@proxy.example:8080`` is a valid proxy URL and its
    # userinfo is a credential; query/fragment rules never see it. Replace the
    # userinfo entirely while keeping the host:port readable for diagnostics.
    if "@" in netloc:
        _, _, hostport = netloc.rpartition("@")
        netloc = f"REDACTED@{hostport}"
        netloc_changed = True
    if not query_changed and not fragment_changed and not netloc_changed:
        return url
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, fragment))


@dataclass
class FetchResponse:
    url: str
    final_url: str
    status: int
    headers: dict[str, str]
    body: bytes
    fetched_at: str
    from_cache: bool = False
    truncated: bool = False
    sha256: str = ""
    # True when a failed live fetch was answered from an expired cache entry.
    # ``fetched_at`` deliberately keeps the original fetch time.
    stale: bool = False
    stale_age_s: float = 0.0
    redirects: list[str] = field(default_factory=list)

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")

    @property
    def text(self) -> str:
        return _decode(self.body, self.content_type)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        import json

        return json.loads(self.body.decode("utf-8", "replace"))

    @property
    def media_kind(self) -> str:
        ct = self.content_type.lower()
        if "pdf" in ct:
            return "pdf"
        if "html" in ct or "xhtml" in ct:
            return "html"
        if ct.startswith("text/plain") or "markdown" in ct:
            return "text"
        if "json" in ct or "xml" in ct:
            return "data"
        return "binary"


class SafeFetcher:
    def __init__(self, settings: Settings, cache: Cache):
        self.s = settings
        self.cache = cache
        self.policy = DestinationPolicy(settings)
        self.headers = HeaderRotator(accept_language=settings.accept_language)
        self.proxy_chain = ProxyChain.from_settings(settings)
        self.rate_limiter = HostRateLimiter(
            min_interval_s=settings.request_min_interval_s,
            burst=settings.per_host_burst,
        )
        self.breaker = CircuitBreaker(
            failure_threshold=settings.circuit_breaker_threshold,
            recovery_s=settings.circuit_breaker_recovery_s,
        )
        self.backoff = BackoffPolicy(
            base_s=settings.backoff_base_s,
            cap_s=settings.backoff_cap_s,
            max_attempts=settings.request_max_attempts,
        )
        self.adaptive = AdaptiveLimiter(
            min_concurrency=1,
            max_concurrency=settings.per_host_concurrency,
        )
        self.telemetry = TelemetryCollector(
            logging.getLogger("weblens.net.client"),
            emit_json=True,
            keep_recent=100,
        )
        self.captcha = BotBlockDetector(enabled=settings.captcha_detection_enabled)
        self.solver = SolverRegistry(settings.captcha_solver_hook)
        limits = httpx.Limits(
            max_connections=settings.max_concurrency * 2,
            max_keepalive_connections=settings.max_concurrency,
            keepalive_expiry=settings.pool_keepalive_s,
        )
        self._client = self._new_client(settings, limits, http2=True)
        # Some origins (notably Yahoo Search) reset HTTP/2 streams immediately.
        # Keep a second connection pool that speaks HTTP/1.1 and fall back to it
        # only after a protocol-level failure, so a broken h2 endpoint does not
        # turn into a provider-wide outage.
        self._client_h1 = self._new_client(settings, limits, http2=False)
        self._global = asyncio.Semaphore(settings.max_concurrency)
        self._per_host: dict[str, asyncio.Semaphore] = {}
        self._host_lock = asyncio.Lock()

    def _new_client(self, settings: Settings, limits: httpx.Limits, *, http2: bool) -> httpx.AsyncClient:
        proxy = self._proxy()
        transport = (
            impersonate_transport(
                proxy=proxy,
                verify=True,
                http2=http2,
                impersonate=settings.tls_profile or "chrome131",
            )
            if settings.tls_impersonate
            else httpx.AsyncHTTPTransport(
                proxy=proxy,
                http2=http2,
                retries=0,
            )
        )
        client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=settings.connect_timeout_s,
                read=settings.read_timeout_s,
                write=settings.read_timeout_s,
                pool=settings.connect_timeout_s,
            ),
            limits=limits,
            transport=transport,
            http2=http2,
            trust_env=False,
        )
        # Swap in the policy-enforcing backend. httpcore's pool keeps TLS SNI
        # tied to the request origin, so connecting to the validated IP is safe.
        if hasattr(client._transport, "_pool"):
            client._transport._pool._network_backend = SafeNetworkBackend(self.policy)  # type: ignore[attr-defined]
        return client

    async def close(self) -> None:
        await asyncio.gather(
            self._client.aclose(),
            self._client_h1.aclose(),
            return_exceptions=True,
        )

    async def fetch(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        max_bytes: int | None = None,
        cache_ttl: float | None = None,
        max_redirects: int | None = None,
        use_cache: bool = True,
        method: str = "GET",
        json_body: Any | None = None,
        content: bytes | None = None,
        timeout_s: float | None = None,
        stale_ok: bool = False,
    ) -> FetchResponse:
        started = time.perf_counter()
        limit = max_bytes or self.s.max_response_bytes
        hops: list[str] = []
        current = normalize_url(decode_bing_redirect(url))
        if not current:
            raise FetchError("invalid or disallowed URL", code=ErrCode.BAD_INPUT)
        redirects = self.s.max_redirects if max_redirects is None else max_redirects
        req_body = content
        req_headers = dict(headers or {})
        if json_body is not None:
            import json as _json

            req_body = _json.dumps(json_body, separators=(",", ":")).encode()
            req_headers["Content-Type"] = "application/json"

        budget = self.s.total_timeout_s if timeout_s is None else timeout_s
        deadline = time.monotonic() + budget if budget and budget > 0 else None
        auth_fp = _auth_fingerprint(req_headers)
        cache_namespace = hashlib.sha256(f"tenant:{validate_tenant(current_tenant.get())}".encode()).hexdigest()
        # Header set for the hop currently being fetched. Starts as the caller's
        # headers and is narrowed (credentials dropped) as soon as a redirect
        # crosses an origin boundary.
        hop_headers: dict[str, str] = dict(req_headers)
        for _hop in range(redirects + 1):
            self.policy.check_hostname(host_of(current))
            key = cache_key(
                "http", cache_namespace, method.upper(), current, auth_fp, (req_body or b"").decode("utf-8", "replace")
            )
            cached_resp: FetchResponse | None = None
            stale_resp: FetchResponse | None = None
            stale_created = 0.0
            if use_cache and self.cache.s.cache_enabled:
                got = await self.cache.get_cached(key, self.s.cache_stale_grace_s)
                if got is not None:
                    body, meta, created, expired = got
                    if not _cacheable_response(dict(meta.get("headers", {}))):
                        await self.cache.delete(key)
                    else:
                        age = time.time() - created
                        ttl = cache_ttl if cache_ttl is not None else self.s.page_cache_ttl_s
                        cached_resp = FetchResponse(
                            url=current,
                            final_url=str(meta.get("final_url", current)),
                            status=int(meta.get("status", 200)),
                            headers=dict(meta.get("headers", {})),
                            body=body,
                            fetched_at=str(meta.get("fetched_at", utc_now_iso())),
                            from_cache=True,
                            truncated=bool(meta.get("truncated", False)),
                            sha256=hashlib.sha256(body).hexdigest(),
                        )
                        if not expired and age < ttl:
                            cached_resp.redirects = list(meta.get("redirects", []))
                            return cached_resp
                        # Keep the expired copy as a fallback only for page-like
                        # GET requests. Search provider APIs and POSTs must see the
                        # real failure so they can fail over to another provider.
                        if stale_ok and method.upper() == "GET" and ttl > 0:
                            stale_resp = cached_resp
                            stale_created = created

            # Rebuild from the CURRENT hop's header set, not the original ones.
            # Starting from ``headers`` every iteration silently resurrected
            # credentials that the redirect logic had stripped, because the loop
            # body overwrote req_headers after the strip had run.
            req_headers_for_hop = dict(hop_headers)
            if cached_resp is not None:
                etag = cached_resp.headers.get("etag")
                lm = cached_resp.headers.get("last-modified")
                if etag:
                    req_headers_for_hop["If-None-Match"] = etag
                if lm:
                    req_headers_for_hop["If-Modified-Since"] = lm

            try:
                resp = await self._managed_request(
                    current,
                    req_headers_for_hop,
                    limit,
                    method.upper(),
                    req_body,
                    deadline=deadline,
                )
            except CaptchaError:
                # Captcha errors are deliberately not handled by stale cache: a
                # gate is a live signal that the caller should know about.
                raise
            except FetchError as exc:
                if stale_resp is not None and _stale_eligible(exc):
                    return _mark_stale(stale_resp, stale_created)
                raise

            _ = time.perf_counter() - started

            if resp.status == 304 and cached_resp is not None:
                cached_resp.from_cache = True
                cached_resp.fetched_at = utc_now_iso()
                await self.cache.set(
                    key,
                    cached_resp.body,
                    {
                        "kind": "http",
                        "final_url": redact_url(cached_resp.final_url),
                        "status": cached_resp.status,
                        "headers": cached_resp.headers,
                        "fetched_at": cached_resp.fetched_at,
                        "truncated": cached_resp.truncated,
                        "redirects": hops,
                    },
                    cache_ttl or self.s.page_cache_ttl_s,
                )
                return cached_resp

            location = resp.headers.get("location")
            if resp.status in REDIRECT_CODES and location:
                nxt = normalize_url(location, base=current)
                if not nxt:
                    raise FetchError(f"redirect to disallowed URL: {location[:100]}", code=ErrCode.BLOCKED_URL)
                if nxt in hops:
                    raise FetchError("redirect loop", code=ErrCode.HTTP)
                # Caller credentials (Tavily's Authorization, Brave's
                # X-Subscription-Token) must not follow a redirect to a different
                # origin. httpx drops Authorization on cross-host redirects;
                # this loop is hand-rolled and previously did not, so a 30x from
                # an API host -- or one injected via a misconfigured base_url --
                # would have forwarded the operator's paid key to the target.
                if not _same_origin(current, nxt):
                    hop_headers = _strip_credentials(hop_headers)
                hops.append(current)
                current = nxt
                continue

            if not resp.ok:
                fetch_err = FetchError(
                    f"HTTP {resp.status} for {redact_url(current)}",
                    code=ErrCode.HTTP,
                    retryable=resp.status in RETRY_CODES,
                    status=resp.status,
                )
                if stale_resp is not None and _stale_eligible(fetch_err):
                    return _mark_stale(stale_resp, stale_created)
                raise fetch_err

            resp.redirects = hops
            resp.final_url = redact_url(current)
            if use_cache and self.cache.s.cache_enabled and resp.status == 200 and _cacheable_response(resp.headers):
                await self.cache.set(
                    key,
                    resp.body,
                    {
                        "kind": "http",
                        "final_url": redact_url(current),
                        "status": resp.status,
                        "headers": {
                            k: v
                            for k, v in resp.headers.items()
                            if k.lower() in {"content-type", "etag", "last-modified", "cache-control", "vary"}
                        },
                        "fetched_at": resp.fetched_at,
                        "truncated": resp.truncated,
                        "redirects": hops,
                    },
                    cache_ttl or self.s.page_cache_ttl_s,
                )
            return resp

        raise FetchError("too many redirects", code=ErrCode.HTTP)

    async def _managed_request(
        self,
        url: str,
        headers: dict[str, str],
        limit: int,
        method: str = "GET",
        body: bytes | None = None,
        *,
        deadline: float | None = None,
    ) -> FetchResponse:
        """Wrap ``_request_once`` with breaker, rate slot, retries, backoff and telemetry."""
        host = host_of(url)
        assert host
        if await self.breaker.is_open(host):
            raise FetchError(f"circuit open for {host}", code=ErrCode.HTTP, retryable=True)
        await self.rate_limiter.wait_slot(host)
        max_attempts = self.s.request_max_attempts
        span = self.telemetry.start(url=redact_url(url), method=method, host=host)
        # Rotate headers per host (and per attempt via jitter) and remember the
        # profile for telemetry + browser context reuse.
        attempt = 1
        last_error: FetchError | None = None
        proxy_desc: ProxyDescriptor | None = None
        proxy_url: str | None = None
        while attempt <= max_attempts:
            span.attempt = attempt
            proxy_desc = await self.proxy_chain.pick(host)
            proxy_url = proxy_desc.url if proxy_desc is not None else None
            # Proxy URLs commonly embed credentials (user:pass@host); telemetry
            # is logged/exported, so redact userinfo before attaching it.
            span.proxy = redact_url(proxy_url) if proxy_url else None
            rotated = self.headers.fetch_headers(host, jitter=attempt, extra=headers)
            profile = self.headers.profile(host, jitter=attempt)
            span.profile = profile.user_agent[:60]
            try:
                resp = await self._request_once(
                    url,
                    rotated,
                    limit,
                    method,
                    body,
                    deadline=deadline,
                )
                await self.breaker.record_success(host)
                if proxy_desc is not None:
                    self.proxy_chain.mark_healthy(proxy_desc)
                await self.adaptive.adjust(host, "success")
                self._emit(span, resp=resp)
                if resp.status in RETRY_CODES:
                    # Treat 429/5xx as a managed retry even if a body came back.
                    retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                    await self.adaptive.adjust(host, "failure")
                    if attempt < max_attempts:
                        await self._backoff_delay(attempt, retry_after, deadline)
                        attempt += 1
                        continue
                if (resp.status in {403, 401} or (resp.status == 200 and len(resp.body) > 0)) and self.captcha:
                    body_text = resp.text
                    blocked, block_type = self.captcha.detect(response=None, text=body_text)
                    if blocked and resp.status in {403, 401}:
                        retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                        solve_result = await self._try_solve(url, rotated, block_type, proxy_url)
                        if solve_result is not None:
                            rotated.update({k: v for k, v in solve_result.items() if isinstance(v, str)})
                            continue
                        await self.adaptive.adjust(host, "blocked")
                        self._emit(span, error="captcha", block_type=block_type, outcome="blocked")
                        raise CaptchaError(
                            f"bot-block ({block_type}) at {host}",
                            block_type=block_type,
                        )
                    if blocked and resp.status == 200:
                        # Soft block served as a 200; record and let caller decide.
                        self._emit(span, resp=resp, block_type=block_type, outcome="blocked")
                await self.adaptive.adjust(host, "success")
                return resp
            except CaptchaError:
                raise
            except FetchError as exc:
                last_error = exc
                await self.breaker.record_failure(host)
                await self.adaptive.adjust(host, "failure" if exc.retryable else "blocked")
                if proxy_desc is not None:
                    await self.proxy_chain.mark_failed(proxy_desc)
                retry_after = _parse_retry_after(exc.block_type or "")
                outcome: Outcome = "failure" if not exc.retryable else "retry"
                self._emit(span, error=exc.message, error_code=str(exc.code), outcome=outcome, retry_after=retry_after)
                if exc.retryable and attempt < max_attempts:
                    await self._backoff_delay(attempt, retry_after, deadline)
                    attempt += 1
                    continue
                raise
        # Should only be reached if the loop exhausted attempts without raising.
        if last_error is not None:
            raise last_error
        raise FetchError(f"exhausted attempts for {host}", code=ErrCode.HTTP, retryable=True)

    async def _try_solve(
        self,
        url: str,
        headers: dict[str, str],
        block_type: BlockType | None,
        proxy_url: str | None,
    ) -> dict[str, Any] | None:
        if not self.solver.is_configured() or block_type is None:
            return None
        return await self.solver.solve(
            url=url,
            headers=headers,
            block_type=block_type,
            proxy=proxy_url,
        )

    async def _backoff_delay(
        self,
        attempt: int,
        retry_after: float | None,
        deadline: float | None,
    ) -> None:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                return
        delay_s = retry_after if retry_after is not None else self.backoff.delay(attempt)
        if deadline is not None:
            delay_s = min(delay_s, max(0.0, deadline - time.monotonic() - 0.1))
        delay_s = max(0.0, delay_s)
        if delay_s > 0:
            # The event-loop timer can fire a few milliseconds early (notably on
            # Windows), which would cut a Retry-After delay short. Sleep against
            # a monotonic deadline until the full delay has actually elapsed.
            until = time.monotonic() + delay_s
            while True:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(remaining)

    def _emit(
        self,
        span: RequestSpan,
        *,
        resp: FetchResponse | None = None,
        error: str | None = None,
        error_code: str | None = None,
        block_type: str | None = None,
        outcome: Outcome | None = None,
        retry_after: float | None = None,
    ) -> None:
        if resp is not None:
            span.finish(
                outcome=outcome or ("success" if resp.ok else "failure"),
                status=resp.status,
                bytes_read=len(resp.body),
                truncated=resp.truncated,
                block_type=block_type,
                retry_after=retry_after,
            )
        else:
            span.finish(
                outcome=outcome or "failure",
                error=error,
                error_code=error_code,
                block_type=block_type,
                retry_after=retry_after,
            )
        self.telemetry.emit(span)

    async def _request_once(
        self,
        url: str,
        headers: dict[str, str],
        limit: int,
        method: str = "GET",
        body: bytes | None = None,
        *,
        deadline: float | None = None,
    ) -> FetchResponse:
        host = host_of(url)
        assert host
        clients = (self._client, self._client_h1)
        # No caller deadline: keep the historical two-round retry across both
        # protocol pools. With a deadline, one HTTP/2 attempt plus one HTTP/1.1
        # fallback fits the budget; repeating both rounds would just time out.
        slots = [*clients, *clients] if deadline is None else list(clients)
        last_error: Exception | None = None
        effective_concurrency = await self.adaptive.limit(host, self.s.per_host_concurrency)
        sem = await self._host_sem(host, effective_concurrency)
        for slot, client in enumerate(slots):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0.05:
                break
            if remaining is None:
                attempt_timeout = self.s.read_timeout_s
            elif len(slots) == 2 and slot == 0:
                # Give the primary attempt most of the budget but reserve
                # enough for the protocol fallback. Without this split a slow
                # HTTP/2 stream consumes the whole research deadline and the
                # HTTP/1.1 pool is never tried.
                attempt_timeout = max(0.1, remaining * 0.65)
            else:
                attempt_timeout = max(0.05, remaining)
            try:
                async with self._global, sem:
                    async with asyncio.timeout(attempt_timeout):
                        async with client.stream(method, url, headers=headers, content=body) as r:
                            hdrs = {k.lower(): v for k, v in r.headers.items()}
                            # httpx silently yields the raw bytes for an
                            # encoding it has no decoder for. Never hand a
                            # compressed body to a parser: ask for identity on
                            # the next protocol pool instead.
                            if not _content_decodable(hdrs.get("content-encoding", "")):
                                last_error = FetchError(
                                    f"unsupported content-encoding from {host}: "
                                    f"{hdrs.get('content-encoding', '')[:40]}",
                                    code=ErrCode.HTTP,
                                    retryable=False,
                                )
                                headers = {**headers, "Accept-Encoding": "identity"}
                                continue
                            # Do not reject solely on Content-Length: a server
                            # can omit or lie about it. Enforce the cap while
                            # streaming and return a marked, truncated body.
                            chunks: list[bytes] = []
                            total = 0
                            truncated = False
                            async for chunk in r.aiter_bytes(65_536):
                                total += len(chunk)
                                if total > limit:
                                    cut = len(chunk) - (total - limit)
                                    if cut > 0:
                                        chunks.append(chunk[:cut])
                                    truncated = True
                                    break
                                chunks.append(chunk)
                            body = b"".join(chunks)
                            return FetchResponse(
                                url=url,
                                final_url=url,
                                status=r.status_code,
                                headers=hdrs,
                                body=body,
                                fetched_at=utc_now_iso(),
                                truncated=truncated,
                                sha256=hashlib.sha256(body).hexdigest(),
                            )
            except (TimeoutError, httpx.TimeoutException) as e:
                last_error = e
                continue
            except (httpx.ProtocolError, httpx.ReadError) as e:
                # Try the HTTP/1.1 pool before retrying the same protocol.
                last_error = e
                continue
            except httpx.HTTPError as e:
                last_error = e
                continue
        if last_error is None:
            raise FetchError(f"deadline exceeded fetching {host}", code=ErrCode.TIMEOUT, retryable=True)
        if isinstance(last_error, FetchError):
            raise last_error
        if isinstance(last_error, (TimeoutError, httpx.TimeoutException)):
            raise FetchError(f"timeout fetching {host}", code=ErrCode.TIMEOUT, retryable=True) from last_error
        if isinstance(last_error, httpx.ProtocolError):
            raise FetchError(
                f"protocol error fetching {host}: {last_error}",
                code=ErrCode.HTTP,
                retryable=True,
            ) from last_error
        raise FetchError(f"failed to fetch {host}", code=ErrCode.HTTP, retryable=True) from last_error

    async def _host_sem(self, host: str, limit: int | None = None) -> asyncio.Semaphore:
        limit = self.s.per_host_concurrency if limit is None else limit
        async with self._host_lock:
            sem = self._per_host.get(host)
            if sem is None or sem._value != limit:  # type: ignore[attr-defined]
                sem = asyncio.Semaphore(max(1, limit))
                self._per_host[host] = sem
            return sem

    def _proxy(self) -> httpx.Proxy | None:
        """Return an httpx-compatible proxy for the current first healthy proxy.

        The transport is created before the request URL is known; the actual
        proxy is selected per-request in ``_managed_request``.  When no proxy is
        configured ``None`` preserves direct transport.
        """
        if not self.proxy_chain.is_configured():
            return None
        desc = next((p for p in self.proxy_chain.descriptors if p.healthy), None)
        if desc is None:
            return None
        return desc.as_httpx()

    async def fetch_text(self, url: str, **kw: Any) -> tuple[str, FetchResponse]:
        r = await self.fetch(url, **kw)
        return r.text, r


def _parse_retry_after(value: str | None) -> float | None:
    """Parse Retry-After header value (seconds or HTTP-date) into a delay."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    for fmt in ("%a, %d %b %Y %H:%M:%S GMT", "%a, %d-%b-%Y %H:%M:%S GMT"):
        try:
            from time import mktime, strptime

            ts = strptime(value, fmt)
            delay = mktime(ts) - time.time()
            return max(0.0, delay)
        except ValueError:
            continue
    return None
