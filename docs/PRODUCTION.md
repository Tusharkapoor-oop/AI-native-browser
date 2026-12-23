# Production validation record

Scope: the `AI-native-browser` export of the WebLens browser engine, version
`0.3.0`. Everything below was executed locally on Windows (Python 3.14 for the
test/lint/type toolchain and offline suite; Python 3.13 for Bandit, packaging and
the fresh-install smoke test). Commands were run in a writable copy of the export tree because
the sandboxed `.tmp-browser-export` location denies directory creation to the
venv Python. CI (`.github/workflows/ci.yml`) runs the same gates on
ubuntu/windows × Python 3.11/3.13, plus a real-Chromium job and a wheel build +
fresh-install smoke job.

## Gates and results

| Gate | Command | Result |
|---|---|---|
| Lint | `ruff check --no-cache src tests benchmarks` | pass, 0 findings |
| Types | `mypy src/weblens` | pass, 0 issues in 88 source files |
| Static security | `bandit -r src/weblens -ll -q` (Python 3.13, bandit 1.9.4) | pass, 0 medium+ findings (warnings only) |
| Offline tests | `pytest tests -q --timeout=120` | 1885 collected, 0 failed, exit 0: Python 3.14 → 1869 passed, 16 skipped (skips are live-Chromium tests plus optional-dependency/platform guards) |
| Coverage gate | `pytest tests --cov=weblens --cov-fail-under=90` | pass on Python 3.14: **92.39%** (13152 / 14236 statements, 1084 missing) |
| Live Chromium | `WEBLENS_LIVE_BROWSER=1 pytest tests/test_browser_optional.py tests/test_browser_live_security.py tests/test_browser_hostile_live.py` | 13 passed in real headless Chromium, run from the fresh-install venv against the installed wheel (Playwright 1.65.3) |
| Packaging | `python -m build` (hatchling) | `ai_native_browser-0.3.0.tar.gz` + `ai_native_browser-0.3.0-py3-none-any.whl` |
| Fresh install | clean Python 3.13 venv, `uv pip install dist/*.whl` | import ok, `weblens --version` → `weblens 0.3.0` |
| Installed MCP surface | `build_server(..., profile="full", allow_stateful=True).list_tools()` from the fresh venv | 27 tools total, 13 `browser_*` tools registered when `WEBLENS_BROWSER_AGENT_ENABLED=true` |
| Installed doctor | `weblens doctor` from the fresh venv (browser enabled, Playwright absent) | `ok=true`, `version=0.3.0`, `browser_readiness.status=degraded`, issues `playwright_not_installed,chromium_not_installed`, dashboard `disabled/dashboard_disabled` |
| Wheel contents | zip inspection | 94 files; no `.env*`, journals, tests or secret files; includes `browser/providers.py`, `browser/readiness.py` and `browser/adblock.py` |

## What was validated

- **Runtime contracts** — tenant isolation, leases/epochs, allowlists, egress
  and SSRF/DNS-rebinding policy, budgets, approval prepare/dispatch binding,
  replay/rebinding/expiry, DOM drift, stale refs, redaction of secrets and URL
  secrets, handoff, screenshot gating, dashboard auth/CSRF/Host/Origin, MCP
  tool registration and gating.
- **HTTP transport hardening** — the Host allowlist is enforced on every route
  (`/`, `/healthz`, `/readyz`, `/metrics`), duplicate `Host` headers and
  non-numeric port suffixes are rejected (400/421), and request bodies are
  capped at 1 MiB (413 above the cap, including chunked bodies) while
  unauthenticated `/mcp` still answers 401 first. Covered by
  `tests/test_deployment_hardening.py`.
- **Adversarial rounds** — Stage 3 Logfare suite, Stage 4 hostile fixtures in
  real headless Chromium, Stage 5 independent adversarial suite (14 defects
  found and fixed). See `docs/BROWSER_SECURITY_AUDIT.md`.
- **Recovery** — secret-free JSONL journal, uncertain-effect recovery report,
  no automatic replay, fail-closed unwritable journal, multi-writer safety.
- **Decision loop and provider** — provider-neutral bounded loop; built-in
  `OpenAICompatibleProvider` tested against a mock HTTP transport for strict
  JSON parsing, whitelisted fields, strict types, credential isolation,
  bounded retries and error redaction.
- **Readiness diagnostics** — `weblens doctor` exposes `browser_readiness`
  (`disabled` / `ready` / `degraded`, install hints, journal/temp-dir
  writability, dashboard mountability) while preserving the legacy
  `browser_agent` fields; probes create no directories and launch no browser.
- **Ad/tracker content filter** — default-on suffix-based host blocking for known
  ad/tracker networks (extra/allow lists, label-boundary matching) plus
  conservative cosmetic CSS; covered by pure helper tests and engine route tests
  (ad hosts aborted, lookalike hosts allowed, allowlist override, disable flags).
  This is a content filter only and adds no CAPTCHA or anti-bot bypass.
- **Packaging and fresh install** — wheel/sdist build, clean-venv install,
  console script, imports, `doctor`, and MCP server tool listing with the
  browser enabled.

## Latent defects found and fixed during validation

Two older, unexercised bugs surfaced while raising coverage and were fixed:

- `MetricsCollector.time_provider()` was written as a generator (`yield` inside
  `try/finally`) but was not decorated with `@contextmanager`, so
  `with metrics.time_provider(...)` raised `TypeError`. It is now a real
  context manager/decorator (`metrics.py`), covered by tests for normal,
  exceptional and decorator usage.
- `ProxyChain.health_check()` built `httpx.Timeout(connect=5, read=10)`, which
  httpx 0.28 rejects (`ValueError`); the broad exception handler then marked
  every proxy unhealthy and `health_check()` always returned `[]`. It now uses
  `httpx.Timeout(10.0, connect=5.0)`, covered by the proxy-chain health tests.
- `test_extract_pdf_uses_installed_pymupdf` imported the optional `pymupdf`
  extra unconditionally, so every CI matrix job failed at the offline test step
  (CI installed only `.[dev,browser]`). The test now calls
  `pytest.importorskip("pymupdf")`, and CI installs `.[dev,browser,pdf]` so the
  PDF extraction path is still exercised.

## Known limits and deferred work

- **No external benchmark.** BrowserGym/WebArena-style evaluations, a real
  hosted or local LLM end-to-end run, and OSWorld-style desktop tasks have not
  been run. The published benchmark is a 30-seed deterministic local-fixture
  comparison against a deliberately naive Playwright script; drift and crash
  recovery rows are mechanism checks. No leadership claim is made.
- **No live model validation.** `OpenAICompatibleProvider` is covered by unit
  and mock-transport tests only; no live Ollama/vLLM/hosted endpoint was called
  in validation.
- **Anti-detection is best-effort.** Challenges are reported `blocked` and never
  worked around.
- **Ad/tracker blocking is not exhaustive.** The built-in list covers common
  third-party ad/analytics/tracker networks; first-party or self-hosted ads and
  unlisted networks still pass. Pages with strict CSP may ignore the cosmetic
  `<style>` injection. Extend or exempt hosts via
  `WEBLENS_BROWSER_ADBLOCK_EXTRA_DOMAINS` / `WEBLENS_BROWSER_ADBLOCK_ALLOW_DOMAINS`.
- **The filter is not a security or anti-bot tool.** It never bypasses CAPTCHAs,
  challenge pages, allowlists, approvals, or the egress/SSRF policy.
- **Non-default ports** stay blocked by destination policy unless private
  networks are enabled.
- **Dashboard** is loopback-oriented and authenticated; it is not intended as an
  internet-facing multi-user console.
- **Bandit on Python 3.14** hung on import in the local environment; Bandit was
  run on Python 3.13. CI pins a normal environment.
