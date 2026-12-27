"""Typed, validated configuration. All values are overridable by environment."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import __version__
from .tenancy import (
    normalise_api_keys,
    normalise_tenant_rate_limits,
    parse_api_keys,
    parse_tenant_rate_limits,
)

_ALLOWED_PROVIDERS = {
    "ddg",
    "brave",
    "tavily",
    "searxng",
    "bing",
    "yahoo",
    "mwmbl",
    "wikipedia",
    "stackexchange",
}


_DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WEBLENS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- search providers -------------------------------------------------
    # Comma-separated order. Supported: ddg, mwmbl, brave, tavily, searxng,
    # bing, yahoo, wikipedia, stackexchange
    # The default chain is deliberately redundant: keyless HTML providers come
    # and go (DuckDuckGo blocks or timeouts entire networks, Bing/Yahoo
    # rate-limit), so a single-provider default silently degrades to two weak
    # sources. mwmbl and wikipedia are always available; bing and yahoo add
    # mainstream index coverage and are tried after them; stackexchange is a
    # narrow technical supplement. Provider health is tracked in the router, so
    # an endpoint that is failing is skipped for a cooldown window instead of
    # stalling every query.
    search_providers: str = "mwmbl,wikipedia,bing,yahoo"
    # Providers tried only when the primary fuse leaves fewer than k accepted
    # results. Narrow supplements (stackexchange for technical questions) add
    # coverage when the general index is thin without competing for top-k
    # precision on every query.
    supplement_providers: str = "stackexchange"
    # Accept both the prefixed settings names and the vendor-standard names
    # commonly placed in `.env` files. The prefixed spelling wins when both are
    # present, so deployment-specific overrides stay unambiguous.
    brave_api_key: str | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices("WEBLENS_BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY", "BRAVE_API_KEY"),
    )
    tavily_api_key: str | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices("WEBLENS_TAVILY_API_KEY", "TAVILY_API_KEY"),
    )
    searxng_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("WEBLENS_SEARXNG_URL", "SEARXNG_URL", "SEARXNG_BASE_URL"),
    )
    # Optional Stack Apps key. The Stack Exchange API is usable without one
    # (300 requests/day per IP); a key raises that quota for deployments that
    # field many technical queries.
    stackexchange_key: str | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices("WEBLENS_STACKEXCHANGE_KEY", "STACKEXCHANGE_KEY"),
    )
    # When a Tavily key is configured, prepend the hosted Tavily provider even
    # if ``search_providers`` does not mention it. Tavily is the fastest and
    # most reliable participant in the fuse; the keyless providers still run as
    # the free backstop. Set False to keep a strictly keyless chain even when a
    # key is present (for example to measure keyless-only quality).
    auto_include_tavily: bool = True
    search_mode: Literal["fallback", "fuse"] = "fuse"
    provider_timeout_s: float = 3.5
    # Quality-guarded early stop for the hosted fast path. Once a Tavily hit is
    # in the accepted pool and the Tavily subset alone holds at least
    # ``k + fuse_early_min_extra`` distinct results across at least
    # ``fuse_early_min_domains`` registrable domains, the router waits
    # ``fuse_grace_s`` for in-flight providers and then cancels the rest. A
    # keyless pool never early-stops: the confirmatory n=40 paired run showed a
    # P@5 loss beyond the pre-registered margin when slow keyless providers were
    # cut. Set ``fuse_soft_timeout_s`` to 0 to always wait for every provider.
    fuse_soft_timeout_s: float = Field(default=2.0, ge=0.0, le=30.0)
    fuse_early_min_extra: int = Field(default=0, ge=0, le=20)
    fuse_early_min_domains: int = Field(default=3, ge=1, le=50)
    fuse_grace_s: float = Field(default=0.25, ge=0.0, le=5.0)
    # One wall-clock budget for the whole search, shared by the primary fuse and
    # the query-expansion recall pass. Without it each pass gets a fresh
    # ``fuse_soft_timeout_s`` and a thin primary result waits for *every*
    # provider, so the p95 tail is set by the slowest provider rather than by
    # the soft timeout. Expansion is skipped once the remaining budget drops
    # below ``search_deadline_min_expansion_s``.
    #
    # Disabled by default (0) until the pre-registered non-inferiority run
    # shows the hard cut does not cost relevance; enable per deployment or in
    # an A/B arm.
    search_deadline_s: float = Field(default=0.0, ge=0.0, le=60.0)
    search_deadline_min_expansion_s: float = Field(default=0.25, ge=0.0, le=10.0)
    # Short-lived cache for fused provider results. Repeated queries (for
    # example a synthesis follow-up hop) reuse the same ranked hit list instead
    # of re-hitting free providers. 0 disables it; provider failures are never
    # cached.
    search_cache_ttl_s: int = Field(default=300, ge=0)
    # Curated "primary source" hints map well-known topics to official URLs.
    # They improve real-world results, but they are author-curated, so any
    # evaluation whose relevance labels were written by the same author is
    # contaminated when they are on. Disable for honest head-to-head
    # comparisons against other search engines.
    use_official_source_hints: bool = True

    # --- network limits ---------------------------------------------------
    connect_timeout_s: float = 4.0
    read_timeout_s: float = 12.0
    total_timeout_s: float = 20.0
    research_fetch_timeout_s: float = 8.0
    max_response_bytes: int = 4_000_000
    max_redirects: int = 5
    max_concurrency: int = 8
    per_host_concurrency: int = 2
    user_agent: str = (
        f"WebLens/{__version__} (+https://github.com/Tusharkapoor-oop/AI-native-browser) "
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
    )
    accept_language: str = "en-US,en;q=0.9"

    # --- security ---------------------------------------------------------
    allow_private_networks: bool = False
    block_hosts: str = ""  # comma-separated deny list (suffix match)
    allow_hosts: str = ""  # outbound SSRF allowlist (optional); empty = any public host

    # X-Forwarded-For handling. Default False: key rate limits on the ASGI peer
    # address and ignore spoofed XFF values. Set True when running behind a
    # trusted reverse proxy that appends the real client IP.
    trust_proxy_headers: bool = False

    # Inbound MCP HTTP transport Host/Origin validation (DNS-rebinding defence).
    # Loopback only by default. Set WEBLENS_ALLOWED_HOSTS / WEBLENS_ALLOWED_ORIGINS
    # (comma-separated) to add public hostnames. Use "*" for explicit opt-out.
    allowed_hosts: str = ",".join(_DEFAULT_ALLOWED_HOSTS)
    allowed_origins: str = ""
    allow_browser: bool = False
    browser_timeout_s: float = 20.0
    # Which engine drives governed browser sessions:
    #   "chromium" - Playwright-launched headless Chromium (default; full JS).
    #   "native"   - WebLens' own static engine (SSRF-safe HTTP + lxml; no
    #                JavaScript, no Playwright dependency; fastest, read-only).
    #   "cdp"      - attach to an already-running Chromium-compatible browser
    #                over CDP at browser_cdp_url (loopback endpoints only, so a
    #                debug port is never exposed to the network).
    #   "devtools" - WebLens' own live engine: launches an installed Chrome /
    #                Chromium / Edge and speaks the DevTools Protocol directly
    #                over a stdlib WebSocket. Full JavaScript, no Playwright or
    #                Node dependency; falls back to nothing if no browser exists.
    browser_backend: Literal["chromium", "native", "cdp", "devtools"] = "chromium"
    # CDP endpoint used by browser_backend="cdp", for example
    # http://127.0.0.1:9222 (Chrome --remote-debugging-port) or the WS endpoint
    # printed by a `serve --cdp`-style browser server. Loopback only.
    browser_cdp_url: str = ""
    # Browser binary for browser_backend="devtools" (Chrome/Chromium/Edge).
    # Empty means auto-discover: WEBLENS_BROWSER_EXECUTABLE, then a Chromium
    # build Playwright already downloaded, then system Chrome/Chromium/Edge.
    browser_executable: str = ""
    # Page-context JavaScript evaluation (`kind="evaluate"` / browser_evaluate).
    # Off by default: arbitrary JS can read storage and perform same-origin
    # writes, so it is opt-in and every evaluation still needs approval.
    browser_evaluate_enabled: bool = False
    # Upper bound for the post-navigation settle probe (network idle then DOM
    # stability). 0 disables the probe and returns as soon as domcontentloaded
    # fires. Kept short so endless beacons/spinners cannot stall a run.
    browser_settle_timeout_s: float = Field(default=2.5, ge=0.0, le=15.0)
    # Interactive browsing is separate from request-scoped JS rendering. Both
    # surfaces are opt-in; enabling rendering does not enable actions.
    browser_agent_enabled: bool = False
    browser_dashboard_enabled: bool = False
    # Loopback-only, key-less dashboard access for ``weblens tray``. The
    # dashboard normally derives its tenant from an API key; this flag lets the
    # desktop companion serve the same "default" tenant the MCP transport uses
    # on an unauthenticated loopback listener. It is bound to 127.0.0.1/::1
    # only, Host-allowlisted, and mutating routes still require the CSRF header
    # plus a same-origin Origin, so a hostile web page cannot read the feed or
    # trigger an action. Never enable it for a non-loopback bind.
    browser_dashboard_local_access: bool = False
    # Size of the in-memory, per-process activity ring buffer that powers the
    # dashboard's live "what is the agent doing" timeline. Entries are
    # redacted and bounded; nothing is persisted to disk.
    browser_activity_max_events: int = Field(default=200, ge=20, le=2000)
    # How many characters of a page/action excerpt appear in each activity
    # entry (the dashboard can still show the full capped text on click).
    # Bounds what a long paragraph can push into the in-memory ring.
    browser_activity_excerpt_chars: int = Field(default=400, ge=80, le=2000)
    # Create a session per goal and close it when the job ends. The background
    # runner is what lets an agent do a multi-step task without holding the
    # tool call open for the whole browsing sequence.
    browser_background_jobs: bool = True
    browser_max_sessions_per_tenant: int = Field(default=4, ge=1, le=32)
    browser_session_idle_s: float = Field(default=600.0, ge=30.0, le=3600.0)
    browser_action_ttl_s: float = Field(default=60.0, ge=1.0, le=300.0)
    browser_max_steps: int = Field(default=40, ge=1, le=200)
    browser_max_typed_bytes: int = Field(default=4096, ge=64, le=65536)
    browser_max_text_chars: int = Field(default=8000, ge=500, le=30000)
    # After a click, poll the post-condition for this many seconds before
    # reporting `unverified`. Delayed effects (a fetch that fills a status box)
    # need a bounded observation window; 0 disables polling.
    browser_verify_timeout_s: float = Field(default=1.0, ge=0.0, le=30.0)
    # Crash/restart recovery metadata. The journal never stores leases,
    # approvals, typed values or page content; it records which actions were
    # in flight so a restart marks them uncertain instead of replaying them.
    # Off by default so a process that never browses writes nothing.
    browser_journal_enabled: bool = False
    # Empty means ``<cache_dir>/browser_journal.jsonl`` when the journal is on.
    browser_journal_path: str = ""
    browser_journal_max_entries: int = Field(default=500, ge=20, le=10000)
    # Directory Chromium uses for its throwaway profile. Empty means the system
    # temp. Some sandboxes deny ``mkdtemp`` under the system temp; pointing this
    # at a writable path is what lets the browser start there without giving up
    # the per-session context isolation the default launch provides.
    browser_temp_dir: str = ""
    # Background by default. The agent's browser is a separate Chromium process
    # with its own throwaway profile and never opens a window on the operator's
    # desktop, so it cannot disturb normal browsing. Set True only to launch it
    # with a visible window for an explicit manual takeover on this machine.
    browser_visible: bool = False
    # Manual takeover (handoff): an operator holding the session lease can pause
    # the agent, take the page over for login / CAPTCHA / sensitive confirmation,
    # then resume it. The takeover auto-expires so a forgotten one cannot freeze
    # a session forever.
    browser_handoff_enabled: bool = True
    browser_handoff_ttl_s: float = Field(default=300.0, ge=10.0, le=3600.0)
    # Network-level ad/tracker blocking for the opt-in browser. This is a
    # content filter, not an anti-bot or challenge-bypass feature. Extra
    # domains are added to the built-in suffix list; allow domains override
    # both. Values are comma/whitespace-separated hostnames.
    browser_adblock_enabled: bool = True
    browser_adblock_cosmetic: bool = True
    # Bundled point-in-time EasyList/EasyPrivacy-derived host and cosmetic
    # snapshot (local package data, attribution in data/adblock/NOTICE.md).
    browser_adblock_bundled_lists: bool = True
    browser_adblock_extra_domains: str = ""
    browser_adblock_allow_domains: str = ""
    # Newline/semicolon/comma-separated paths to local Adblock Plus / uBlock
    # Origin filter-list files (for example EasyList). Lists are read from the
    # local filesystem only - the browser never fetches a filter list over the
    # network. Unsupported or unknown options are ignored conservatively.
    browser_adblock_filter_lists: str = ""

    # --- cache ------------------------------------------------------------
    cache_dir: Path = Field(default_factory=lambda: Path.home() / ".weblens")
    cache_enabled: bool = True
    # Logical payload cap (compressed value + metadata bytes), not SQLite file
    # size. 0 disables eviction.
    cache_max_bytes: int = Field(default=512 * 1024 * 1024, ge=0)
    page_cache_ttl_s: int = 86_400
    robots_cache_ttl_s: int = 3_600
    # Fail-open by default: missing/malformed robots.txt still allows crawling.
    # Set True to deny all on any robots.txt fetch/parse failure.
    robots_fail_closed: bool = False
    # Optional shared cache for multi-instance deployments. SQLite remains the
    # zero-dependency default; Redis is selected explicitly and fails open as a
    # cache miss rather than breaking a request.
    cache_backend: Literal["sqlite", "redis"] = "sqlite"
    # When a live page fetch fails (timeout, protocol error, retryable 5xx), an
    # expired cached copy may still be served for this many seconds. Stale
    # responses keep their original fetched_at and are marked stale, so
    # provenance is never rewritten. 0 disables stale fallback.
    cache_stale_grace_s: int = Field(default=604_800, ge=0)
    redis_url: str = Field(default="redis://127.0.0.1:6379/0", repr=False)
    redis_namespace: str = "weblens"
    redis_socket_timeout_s: float = Field(default=1.0, gt=0, le=30)
    redis_max_connections: int = Field(default=32, ge=1, le=1000)

    # --- managed fetching / anti-bot --------------------------------------
    request_max_attempts: int = Field(default=3, ge=1, le=10)
    request_min_interval_s: float = Field(default=1.0, ge=0.0)
    per_host_burst: int = Field(default=3, ge=1)
    session_reuse: bool = True
    tls_impersonate: bool = False
    tls_profile: str = "chrome131"
    cookie_persistence: bool = True

    # --- proxy ------------------------------------------------------------
    proxy_list: str = ""
    proxy_rotate_strategy: Literal["round_robin", "random", "per_host"] = "per_host"
    proxy_required: bool = False
    proxy_health_url: str = "https://www.google.com/generate_204"

    # --- captcha / bot-block -----------------------------------------------
    captcha_solver_hook: str | None = None
    captcha_detection_enabled: bool = True

    # --- resilience -------------------------------------------------------
    circuit_breaker_threshold: int = Field(default=5, ge=1)
    circuit_breaker_recovery_s: float = Field(default=30.0, gt=0.0)
    backoff_base_s: float = 1.0
    backoff_cap_s: float = 60.0
    retry_after_max_s: float = 300.0
    adaptive_concurrency: bool = False

    # --- connection pool --------------------------------------------------
    pool_keepalive_s: float = 60.0
    pool_max_idle_per_host: int = 5

    # --- output budgets ---------------------------------------------------
    max_search_tokens: int = 600
    max_extract_tokens: int = 1_500
    max_research_tokens: int = 2_000
    default_results: int = 5

    # Optional search snippet enrichment. 0 keeps search on the fast path;
    # set it to 1-5 to replace the first N provider blurbs with a relevant
    # passage from the page. The trade-off is a bounded number of parallel
    # page fetches, so it is opt-in rather than a silent latency increase.
    search_enrich_top: int = Field(default=0, ge=0, le=10)
    search_enrich_timeout_s: float = Field(default=2.5, gt=0, le=30)

    # --- router / provider resilience -------------------------------------
    provider_cooldown_threshold: int = 3
    provider_cooldown_s: float = 60.0
    enable_keyless_fallback: bool = True
    fuse_early_stop_provider_tier: Literal["tavily", "keyed", "any"] = "tavily"
    fuse_min_results_ratio: float = 1.0

    # --- deep research loop -----------------------------------------------
    research_max_iterations: int = Field(default=3, ge=1, le=12)
    research_max_searches_per_iteration: int = Field(default=3, ge=1, le=10)
    research_max_pages_per_iteration: int = Field(default=6, ge=1, le=20)
    research_min_signal_noise: float = Field(default=0.25, ge=0.0, le=1.0)
    research_domain_tiers: dict[str, int] = Field(
        default_factory=lambda: {
            "gov": 2,
            "edu": 2,
            "org": 1,
            "github.com": 1,
            "docs": 1,
            "api": 1,
        }
    )

    # --- metrics / observability ------------------------------------------
    enable_metrics: bool = False
    metrics_port: int | None = None

    # --- local dense retrieval -------------------------------------------
    # Crawl2RAG uses BM25 by default. When a local all-MiniLM-L6-v2 ONNX model
    # directory is available, hybrid retrieval adds dense candidates and fuses
    # them with BM25. The model is never downloaded implicitly.
    embedding_enabled: bool = True
    embedding_model_dir: Path | None = None
    embedding_max_length: int = Field(default=256, ge=32, le=512)
    embedding_batch_size: int = Field(default=16, ge=1, le=128)
    embedding_max_scan: int = Field(default=50_000, ge=1)

    # --- server -----------------------------------------------------------
    # Latency classes are opt-in. An omitted request keeps the established
    # individual timing settings instead of silently selecting a new policy.
    budget_class: Literal["fast", "balanced", "thorough"] | None = None
    negative_cache_enabled: bool = True
    negative_cache_ttl_s: int = Field(default=30, ge=1, le=300)
    prewarm_enabled: bool = True

    http_host: str = "127.0.0.1"
    # Render, Cloudflare Containers, Google Cloud Run and Heroku all inject the
    # listen port as $PORT and route only to that port. Reading it here means the
    # image binds where the platform sends traffic; without it the server bound
    # 8765 and every platform health check failed. Explicit WEBLENS_HTTP_PORT
    # still wins because it is the more specific name.
    http_port: int = Field(
        default=8765,
        validation_alias=AliasChoices("WEBLENS_HTTP_PORT", "PORT"),
    )
    http_token: str | None = Field(default=None, repr=False)
    # JSON {"tenant": "key"} or comma-separated tenant=key pairs. The legacy
    # single http_token maps to the "default" tenant.
    api_keys: str = Field(default="", repr=False)
    tenant_rate_limits: str = ""
    http_rate_limit_per_minute: int = Field(default=120, ge=1, le=100_000)
    http_auth_failure_limit_per_minute: int = Field(default=60, ge=1, le=100_000)
    # Hard cap on an HTTP request body in bytes. The MCP SDK defaults to 4 MiB,
    # which lets an authenticated caller force multi-megabyte reads per
    # request; 1 MiB is far above any tool argument a client legitimately
    # sends and oversized requests get 413 before the body reaches a handler.
    http_max_request_body_bytes: int = Field(default=1_048_576, ge=1_024, le=16_777_216)
    log_level: str = "INFO"
    mcp_profile: Literal["core", "research", "full"] = "core"

    @field_validator("search_providers")
    @classmethod
    def _providers(cls, v: str) -> str:
        names = [p.strip().lower() for p in v.split(",") if p.strip()]
        bad = [p for p in names if p not in _ALLOWED_PROVIDERS]
        if bad:
            raise ValueError(f"unknown search provider(s): {bad}; allowed={sorted(_ALLOWED_PROVIDERS)}")
        return ",".join(names)

    @field_validator("supplement_providers")
    @classmethod
    def _supplement_providers(cls, v: str) -> str:
        names = [p.strip().lower() for p in v.split(",") if p.strip()]
        bad = [p for p in names if p not in _ALLOWED_PROVIDERS]
        if bad:
            raise ValueError(f"unknown search provider(s): {bad}; allowed={sorted(_ALLOWED_PROVIDERS)}")
        return ",".join(names)

    @field_validator("cache_dir", mode="after")
    @classmethod
    def _expand_cache_dir(cls, v: Path) -> Path:
        # A literal "~" in WEBLENS_CACHE_DIR must not create a "~" directory in
        # the working directory.
        return v.expanduser()

    @field_validator("embedding_model_dir", mode="after")
    @classmethod
    def _expand_embedding_model_dir(cls, v: Path | None) -> Path | None:
        return v.expanduser() if v is not None else None

    @field_validator("api_keys")
    @classmethod
    def _api_keys(cls, v: str) -> str:
        return normalise_api_keys(v)

    @field_validator("tenant_rate_limits")
    @classmethod
    def _tenant_rate_limits(cls, v: str) -> str:
        return normalise_tenant_rate_limits(v)

    @field_validator("redis_namespace")
    @classmethod
    def _redis_namespace(cls, v: str) -> str:
        value = (v or "").strip()
        if not value or any(ch.isspace() or ch == ":" for ch in value):
            raise ValueError("redis_namespace must be non-empty and contain no whitespace or ':'")
        return value

    @property
    def provider_list(self) -> list[str]:
        return [p for p in self.search_providers.split(",") if p]

    @property
    def supplement_list(self) -> list[str]:
        return [p for p in self.supplement_providers.split(",") if p]

    @property
    def host_allowlist(self) -> tuple[str, ...]:
        """Outbound hosts permitted by DestinationPolicy when not empty."""
        return tuple(h.strip().lower() for h in self.allow_hosts.split(",") if h.strip())

    @property
    def mcp_host_allowlist(self) -> tuple[str, ...]:
        """Inbound Host header values accepted by the MCP HTTP transport.

        A blank setting falls back to loopback instead of disabling
        DNS-rebinding protection; opting out requires an explicit ``"*"``.
        """
        hosts = tuple(h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip())
        return hosts or _DEFAULT_ALLOWED_HOSTS

    @property
    def origin_allowlist(self) -> tuple[str, ...]:
        """Origins permitted by the MCP DNS-rebinding middleware."""
        return tuple(o.strip().lower() for o in self.allowed_origins.split(",") if o.strip())

    @property
    def denylist(self) -> tuple[str, ...]:
        return tuple(h.strip().lower() for h in self.block_hosts.split(",") if h.strip())

    # Backward-compatible alias: outbound SSRF allowlist.
    @property
    def allowlist(self) -> tuple[str, ...]:
        return self.host_allowlist

    @property
    def api_key_map(self) -> dict[str, str]:
        return parse_api_keys(self.api_keys)

    @property
    def tenant_rate_limit_map(self) -> dict[str, int]:
        return parse_tenant_rate_limits(self.tenant_rate_limits)

    def ensure_dirs(self) -> None:
        # Only the cache backend owns cache_dir; with caching disabled nothing
        # in this process needs the directory to exist yet (journal, tenant DB
        # and app stores create their own parents on first write).
        if self.cache_enabled:
            self.cache_dir.mkdir(parents=True, exist_ok=True)


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
        _settings.ensure_dirs()
    return _settings


def reset_settings() -> None:
    """Test helper: drop the cached settings object."""
    global _settings
    _settings = None
