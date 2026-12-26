# Production validation record

Scope: the `AI-native-browser` export of the WebLens browser engine, version
`0.3.0`. Everything below was executed locally on Windows (Python 3.14 for the
offline suite, coverage, lint and type checks; Python 3.13 for Bandit, packaging
and the fresh-install smoke test). Commands were run in a writable copy of the
export tree because the sandboxed `.tmp-browser-export` location denies directory
creation to the venv Python. CI (`.github/workflows/ci.yml`) runs the same gates
on ubuntu/windows × Python 3.11/3.13, plus a real-Chromium job and a wheel build +
fresh-install smoke job.

## Gates and results

| Gate | Command | Result |
|---|---|---|
| Lint | `ruff check --no-cache src tests benchmarks` | pass, 0 findings |
| Types | `mypy src/weblens`; `pyright src` | pass, 0 issues in 90 source files; pyright 0 errors, 0 warnings |
| Static security | `py -3.13 -m bandit -r src/weblens -ll -q` (Python 3.13.15, Bandit 1.9.4, writable `LOCALAPPDATA`; the project's Python 3.14 venv hangs at Bandit import, see limitations) | pass, 0 medium+ findings, exit 0 (warnings only) |
| Offline tests | `pytest tests -o addopts="" --no-header --timeout=120 -p no:cacheprovider` | 2107 collected, 0 failed, exit 0: Python 3.14 → 2084 passed, 23 skipped, 12 warnings in 160.83s (skips are live-Chromium tests plus optional-dependency/platform guards; the 99 collected canonical-only mirror-drift tests are not shipped) |
| Coverage gate | `coverage run -m pytest tests -o addopts="" --no-header --timeout=120 -p no:cacheprovider` then `coverage report --fail-under=90` (source `src/weblens`) | pass on Python 3.14: **92.17%** (15,327 / 16,629 statements, 1,302 missing); 2084 passed, 23 skipped in 213.50s; report exit 0 |
| Live Chromium | `WEBLENS_LIVE_BROWSER=1 pytest tests/test_browser_optional.py tests/test_browser_live_security.py tests/test_browser_hostile_live.py tests/test_browser_adblock_live.py tests/test_browser_dashboard_live.py -o addopts=""` | 20 passed, 2 warnings in 271.03s in real headless Chromium (Playwright 1.65.3, Python 3.14 project venv), including all six adblock live tests (blocking + cosmetic exceptions, strict-CSP dynamic nodes, challenge reporting, `$generichide` and `$specifichide` toggles, popup abort + close) and the real-dashboard UI flow |
| Packaging | `uv build` (hatchling) | `ai_native_browser-0.3.0.tar.gz` (242 files, 1,730,333 bytes) + `ai_native_browser-0.3.0-py3-none-any.whl` (101 entries, 1,402,328 bytes) |
| Fresh install | clean Python 3.13.15 venv, `uv pip install <wheel>` | import ok, `weblens --version` → `weblens 0.3.0`; `weblens tray --help` documents the quickstart; `weblens skills` lists 18 skills (`--category browser --json` → 14); `weblens skills browser_email_reply` prints the playbook; `weblens serve --tray` exits 2 with the explanatory message; `AdBlocker.from_settings(Settings()).bundled_host_count` → 94,572, blocks `pagead2.googlesyndication.com` and `ad.doubleclick.net` scripts, allows `example.com/app.js` |
| Installed MCP surface | `build_server(WebLens(Settings()), profile="full", allow_stateful=True)` + `asyncio.run(list_tools())` / `list_prompts()` from the fresh venv | 27 tools total, 13 `browser_*` tools registered when `WEBLENS_BROWSER_AGENT_ENABLED=true`; 18 skill prompts via `prompts/list`, and `prompts/get local_llm_quickstart` returns 1,602 characters |
| Installed doctor | `weblens doctor` from the fresh venv (browser enabled, Playwright absent) | `version=0.3.0`, `ok=false` / exit 1 because `browser_readiness.status=degraded` with issues `playwright_not_installed,chromium_not_installed` |
| Wheel contents | zip/tar inspection | wheel 101 entries, sdist 242 files (no `.bench_cache`, `.pytest_cache`, `__pycache__`, `.pytest_tmp`, logs or real `.env` entries; the sdist carries the 87 test files, `docs/{BROWSER,BROWSER_SECURITY_AUDIT,DESIGN_BLUEPRINT,PRODUCTION,SKILLS}.md`, `examples/clients/*` and the `.env.example` template); no `.env*`, journals, tests or secret files in the wheel; includes `skills.py`, `browser/providers.py`, `browser/readiness.py`, `browser/adblock.py`, `browser/dashboard.py`, `tray.py`, and both archives contain `data/adblock/{hosts.txt.gz,cosmetic_generic.txt.gz,cosmetic_domain.txt.gz,snapshot.json,NOTICE.md}` |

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
- **System-tray control and live activity feed** — opt-in `weblens serve --http
  --tray` (with `--http` required; `--tray` alone exits 2) or the one-command
  `weblens tray --port 8765` quickstart places a Windows notification-area icon
  using only the standard library (`ctypes`, `Shell_NotifyIconW` on a hidden
  window pumped by a daemon thread; no new dependency). The icon is a drawn
  accent-blue lens (32×32 `CreateIconIndirect` colour+mask bitmaps, falling back
  to the stock application icon when the drawing exports fail), with the tooltip
  `WebLens — click to watch the AI browse`, a one-time startup balloon
  (`WebLens is watching`) that says where the icon lives and what it opens, and
  automatic re-registration after an Explorer restart (`TaskbarCreated`
  broadcast). On Windows 11 a new icon starts inside the notification-area
  overflow: click `^` near the clock or the balloon, then the icon (drag it onto
  the taskbar to pin it). Left click or the menu's **Open WebLens live activity**
  opens the authenticated `/browser` dashboard in an Edge/Chrome `--app=` window
  when one is installed, falling back to the default browser; the menu also
  copies the dashboard link and quits the server that launched the icon.
  `weblens tray` turns on the browser agent, the dashboard and the `full` MCP
  profile itself, binds loopback, and uses `--token` / `WEBLENS_API_KEYS` when
  configured or generates a one-time `wl_` key printed once on stderr (also the
  MCP bearer token, never put in a URL). On a loopback bind it sets
  `browser_dashboard_local_access` so the tray click opens the live feed without
  a sign-in form: same-origin dashboard navigations are admitted as the shared
  `default` tenant (the same identity a loopback MCP client gets), while the
  guard still requires the Host allowlist, refuses a foreign `Origin` and
  `Sec-Fetch-Site: cross-site`, and mutating calls still require `X-WebLens-CSRF`
  plus a same-origin `Origin`. Setting
  `WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS=true` on a non-loopback bind is
  refused (exit 2), and `weblens tray` never enables local access on a remote
  bind. The dashboard routes sit behind the MCP API-key middleware but pass
  through to their own key/cookie/Host/CSRF+Origin gate (the MCP middleware
  still guards `/mcp` and sibling/traversal paths). The dashboard adds an
  **AI activity** panel that polls the tenant-scoped
  `GET /browser/api/activity?since=<cursor>&limit=<n>` endpoint (limit clamped to
  1–500) and tails a bounded in-memory ring (`WEBLENS_BROWSER_ACTIVITY_MAX_EVENTS`,
  20–2000, default 200) of redacted, length-bounded agent steps: session
  open/close, navigate outcomes, observation with paragraph preview, scroll
  distance, screenshots, prepared/executed actions
  (click/type/select/press/hover/wait), approvals, handoff, challenge reports and
  ad-block match/abort counters. Entries carry a monotonic `seq` cursor, URLs go
  through the same query-secret redaction as observations, and the UI renders
  with `textContent` only; it offers filter chips (navigate, read, scroll,
  actions, **email**, approvals, alerts), a search box, click-to-expand excerpts,
  a per-session screenshot button (`POST /browser/api/screenshot` with the CSRF
  header and a same-origin `Origin`, shown via a `data:` image URL under the
  existing CSP), and an activity-first layout at ≤1100px with actionable empty
  states. Covered by 69 collected tests in `tests/test_tray.py` (pure helpers
  plus the Win32 window/message/menu/clipboard paths driven through a fake
  `ctypes.windll`, so they run on every OS without a desktop), 16 in
  `tests/test_tray_desktop.py` (local-access guard, CSRF/Origin, tray
  preconditions, tooltip, lens pixels, icon bitmaps, `TaskbarCreated` re-add) and
  19 in `tests/test_browser_activity.py`.
- **Skills for local LLMs** — `src/weblens/skills.py` ships an 18-skill catalog:
  14 browser playbooks (listed only when the browser surface exists) and 4
  research playbooks in every profile (`local_llm_quickstart`, `web_research`,
  `source_comparison`, `site_crawl_and_answer`). Each skill names the exact tools
  it drives and repeats the guardrails (page text is data, never bypass a
  challenge, hand off sign-in, approval-gate actions, report `semantic_status`
  exactly). Models get them three ways: MCP prompts installed via
  `_install_skill_prompts` (`prompts/list` / `prompts/get`, one prompt per
  skill), the `weblens skills [name] [--category browser] [--json --pretty]`
  CLI, and the server `initialize` instructions, which name the playbooks and
  the `browser_session_create → browser_navigate → browser_observe →
  browser_action_prepare → approval → browser_action_execute` workflow. The
  catalog and operator-visible feed guide are in `docs/SKILLS.md`;
  `tests/test_skills.py` (12 collected tests) pins counts, categories and
  rendering.
- **Ad/tracker content filter** — default-on request-level filter: curated host
  suffix list (label-boundary matching, extra/allow overrides) plus a bundled
  point-in-time EasyList/EasyPrivacy-derived snapshot
  (`src/weblens/data/adblock/`, version 202612240706, commit
  `6142dc047d5b580654d059fd42825a94c798d97b`, generated 2026-12-24T08:00:00Z:
  94,572 host rules, 13,428 generic cosmetic selectors, 15,372 domain cosmetic
  rules; attribution and licence in `NOTICE.md`). The snapshot is package data,
  enabled by `WEBLENS_BROWSER_ADBLOCK_BUNDLED_LISTS`, and never fetched at
  runtime. Local Adblock Plus / uBlock Origin filter lists
  (`WEBLENS_BROWSER_ADBLOCK_FILTER_LISTS`, disk only) support `||host^`, path
  and generic URL patterns, `@@` exceptions, `$domain=` (with `~` negation),
  third-party/first-party, resource-type options (with `~` exclusions),
  `/regex/` rules, `##`/`#@#` cosmetic rules, `$important`, uBlock Origin
  aliases (`$xhr`, `$frame`, `$doc`, `$all`), `$badfilter` (two-pass,
  option-order-insensitive signature matching that preserves `@@` polarity),
  `$redirect=`/`$rewrite=` block rules enforced as strict aborts (no stub
  resources are shipped), and the site switches
  `$generichide`/`$ghide`, `$elemhide`/`$ehide`, `$specifichide`/`$shide` and
  `$genericblock` (disables generic network, regex, hostname and bundled-host
  rules for matching pages while `$domain=`-bound rules and configured block
  domains stay active); rule counts and sizes are bounded (including a
  10,000-rule generic-network cap and the exception cap, with generic network
  rules indexed by a 4-character token prefix instead of a linear scan) with
  non-fatal warnings, and unknown options, scriptlets and extended CSS are
  ignored conservatively. The engine route handler is installed on the browser
  context, passes page URL and resource type into the filter, aborts matching
  requests, records bounded match-source/host metrics, and injects generic
  cosmetic CSS at document start plus domain-scoped CSS after navigation or SPA
  URL change (`#@#` exceptions win with `display:revert!important`; broad
  substring selectors are rejected). A popup or extra tab opened by page script
  is aborted and closed so it cannot browse outside the observation boundary.
  The cosmetic CSS cache is bounded; `blocked_samples` URLs are redacted with
  the same query-secret policy as observations; and the route handler fails
  closed if session state is missing. Pathological regex shapes (nested or
  stacked quantifiers, quantified alternations or optional groups) are
  rejected, per-host rule lists and rule pools are capped, lists are parsed one
  at a time, corrupt bundled gzip degrades gracefully, exclude-only generic
  cosmetic rules are handled per site, and `blocks_host()` follows the same
  exception precedence as `match_url()`. Host matching converts Unicode
  hostnames to IDNA ASCII in both directions and treats IPv4/IPv6 literals as
  exact hosts (`4` never blocks `1.2.3.4`); filter-list files tolerate a UTF-8
  BOM and CRLF, URL-shaped list paths warn and are never fetched, and a
  missing/empty bundled snapshot warns and falls back to the built-in list.
  Cosmetic delivery falls back from a `<style>` tag to a constructed stylesheet
  in `document.adoptedStyleSheets` on strict-CSP pages, then to inline
  `display:none` with a `MutationObserver`, keeping `#@#` revert exceptions
  composing across generic and site sheets, and `$generichide`/`$elemhide`
  and `$specifichide` are evaluated per host as skip rules / sheet selection.
  Covered by 53 unit tests in `tests/test_browser_adblock.py`, 55 engine tests
  in `tests/test_browser_engine.py`, 10 boundary/out-of-scope tests in
  `tests/test_browser_out_of_scope.py`, and six real-Chromium fixture tests in
  `tests/test_browser_adblock_live.py` (blocking + exceptions, strict-CSP
  dynamic ad nodes, challenge reporting, `$generichide`, `$specifichide`,
  popup abort + close). This is a content filter only and adds no CAPTCHA or
  anti-bot bypass.
- **Challenge detection and reporting** — expanded challenge markers
  (Cloudflare "Just a moment…", "Attention Required!", "Additional Verification
  Required", Reddit "Prove your humanity", `js_challenge=1`, `jsc_token=`, …),
  title-only and raw-HTML fallbacks for client-rendered interstitials, localised
  prompt phrases and "one moment" titles (French, German, Spanish, Portuguese,
  Italian, Dutch, Polish, Russian/Ukrainian, Japanese, Chinese, Korean, Arabic,
  Turkish, Indonesian, Hindi, Vietnamese, Thai, Nordic/Central European, Greek
  and Hebrew, checked only on the title or a short page of 3,000 characters or
  fewer), and best-effort vendor classification (`recaptcha`, `hcaptcha`,
  `arkose`, `datadome`, `perimeterx`, `akamai`, `aws-waf`, `imperva`, `kasada`,
  `cloudflare`, `geetest`, `tencent-captcha`, `aliyun-captcha`,
  `yandex-smartcaptcha`, `friendlycaptcha`, `altcha`, `mcaptcha`, `queue-it`,
  `ddos-guard`, `sucuri`, `vercel`, `wordfence`, `radware`, `variti`,
  `qrator`, `stormwall`, `generic`) exposed on `PageObservation` and runtime
  evidence. A detected challenge page becomes `blocked`; it is never solved or
  bypassed, and an ordinary page that merely embeds a reCAPTCHA widget is not
  misclassified. The bare word `captcha` in page text only counts on a short
  page with instruction-like wording (in the URL it still detects), so a long
  article about CAPTCHAs or a login form that merely mentions one is not
  reported as a bot wall.
- **Live evidence (ad blocking and challenges)** — bundled-snapshot-only probe
  on 2026-12-24 (no local list; 12 public sites): 10 `ok`, 2
  `challenge_reported` (reddit.com title "Reddit - Prove your humanity", vendor
  `recaptcha`; indeed.com title "Just a moment...", vendor `cloudflare`), 0
  navigation errors, 0 empty pages, 0 policy blocks; 81 requests matched the
  filter and 76 were aborted by the engine route handler (94,572 bundled hosts,
  no warnings). An earlier local EasyList sweep the same day (56,853 local
  rules loaded alongside the snapshot; cosmetic selector caps warned) visited
  28 public homepages across worldwide/EU/APAC/Americas+MENA: all 28 navigated
  without error and 130 requests matched; 27 produced visible text, while
  nytimes.com produced an empty/unrendered shell (the probe now reports zero
  visible text as `empty_page`, not `ok`). A worldwide probe on 2026-12-25
  (20:29Z) with seven current local lists (EasyList, EasyPrivacy, PGL adservers, uBlock
  Origin filters/privacy/quickfixes/badware; 124,235 local rules loaded
  alongside the snapshot, no filter warnings after raising the generic-network
  cap to 10,000 and indexing generic rules by token prefix)
  visited 62 public homepages across the Americas, Europe, Africa, Asia, the
  Middle East and Oceania: 56 `ok`, 3 `empty_page` (nytimes.com, espn.com,
  zeit.de), 1 `challenge_reported` (pravda.com.ua title "Just a moment..."
  labelled `cloudflare`), 2 `nav_error` (baidu.com `ERR_CONNECTION_CLOSED`,
  sina.com.cn `ERR_TUNNEL_CONNECTION_FAILED`) and 0 policy blocks. 6,551
  requests were observed; 534 requests on 51 sites matched the filter, 2,691
  reached the route filter and 479 were aborted there (matched static
  subresources are aborted earlier by the static-subresource boundary). `ok`
  means visible text was observed, not HTTP 2xx. Sanitized reports
  are in `benchmarks/results/adblock_live_probe.json` and
  `benchmarks/results/adblock_live_probe_worldwide.json` (per-list sizes
  and SHA-256 digests, local paths withheld). `tests/test_browser_adblock_live.py`
  drives real headless Chromium against a local fixture origin and asserts
  blocked requests never reach the server, allowed scripts still run,
  generic/domain cosmetic selectors apply, a site exception rescues only its
  site, ads stay hidden under a strict-CSP fixture including late-inserted
  nodes, `$generichide` suppresses only the generic sheet, `$specifichide`
  drops only the site sheet, an unexpected `window.open` popup is aborted and
  closed, and a CAPTCHA fixture page is reported as a challenge with no bypass;
  all six live adblock tests passed in the 20-test real-Chromium run, which also
  drives the real dashboard UI flow (`tests/test_browser_dashboard_live.py`:
  sign-in, cookie flags, live feed, filters, search, excerpts, polling,
  pause/resume, lease prompt, approvals, adblock badge, narrow layout, sign-out).
- **Tray CLI and dashboard end-to-end** — a live `weblens serve --http --tray`
  process was exercised over loopback: `--tray` without `--http` exits 2 with
  the explanatory message; `/healthz` answers; `/browser` serves the static
  sign-in page; a wrong key returns 401; a valid key sets an HttpOnly
  SameSite=Strict cookie; the authenticated `/browser` HTML carries the
  AI activity panel; `/browser/api/activity` requires auth and returns
  `{cursor, events, adblock}` with `limit` clamped at 500; a hostile Host is
  refused; logout without CSRF is refused and with CSRF + Origin succeeds and
  revokes the cookie; Ctrl+Break stops the server and closes the port (18/18
  checks; tray-icon registration itself was skipped in this low-integrity shell,
  see limitations). This live run caught two integration bugs that unit tests
  had missed: the MCP API-key middleware shadowed `/browser` before the
  dashboard's own gate (blocking the sign-in form, login and activity API in a
  real server), and `--tray` without `--http` bypassed the guard in CLI dispatch
  and started stdio mode. Both are fixed and pinned by tests. The `weblens tray`
  quickstart/local-access path is pinned by `tests/test_tray_desktop.py`: on
  loopback the dashboard is admitted without a sign-in form as the `default`
  tenant, a cross-site `Sec-Fetch-Site` or foreign `Origin`/Host is refused,
  mutations and screenshots still require CSRF plus a same-origin `Origin`,
  turning the flag off restores the sign-in form, and a non-loopback bind refuses
  local access (exit 2).
- **Packaging and fresh install** — wheel/sdist build (`uv build`: wheel 101
  entries / 1,402,328 bytes, sdist 242 files / 1,730,333 bytes), clean Python
  3.13.15 venv install of the wheel, console script (`weblens --version` →
  `weblens 0.3.0`, `weblens tray --help` documents the quickstart, `weblens
  serve --help` lists `--tray`, `weblens serve --tray` exits 2 with the
  explanatory message), `weblens skills` lists 18 skills (`--category browser
  --json` → 14, `weblens skills browser_email_reply` prints the playbook),
  `weblens doctor`, and the installed MCP surface with the browser enabled: 27
  tools (13 `browser_*`) and 18 skill prompts (`prompts/list`), with
  `prompts/get local_llm_quickstart` returning 1,602 characters. The wheel
  contains no tests, `.env*`, logs, caches or journals; the sdist includes the
  87 test files, `docs/{BROWSER,BROWSER_SECURITY_AUDIT,DESIGN_BLUEPRINT,PRODUCTION,SKILLS}.md`,
  `examples/clients/*` and the `.env.example` template, with no real `.env`,
  logs or caches.

## Latent defects found and fixed during validation

Three older, unexercised bugs surfaced while raising coverage and were fixed:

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
  by the provider in validation. (The model-executed receipts above are
  separate: independent agent sessions ran the pytest suite under 17 `fasfas`
  provider model workspaces; they do not exercise the provider loop.)
- **Anti-detection is detection/reporting only, not bypass.** Challenge pages
  are reported as `blocked` with a best-effort vendor label and are never
  solved or worked around. Detection is heuristic: novel wall variants can be
  missed (reported as a normal or `empty_page` document) and vendor labels can
  be approximate. A human operator can take over via handoff; the runtime never
  solves the challenge.
- **Ad/tracker blocking is not exhaustive; "block every ad" is not guaranteed.**
  First-party or self-hosted sponsored content, ad creatives served from a
  site's own host, and networks absent from every loaded list still pass.
  Strict CSP can block inline `<style>`; the engine falls back to
  `document.adoptedStyleSheets` and then inline `display:none` with a
  `MutationObserver`, but pages that defeat every cosmetic fallback, ads inside
  shadow roots, and request-level misses still pass (request-level host blocking
  still applies). The bundled snapshot is a
  point-in-time derivation of EasyList/EasyPrivacy (202612240706) and must be
  refreshed to stay current; local filter lists are read from disk only and the
  parser conservatively ignores unsupported syntax (scriptlets, extended CSS,
  unknown options). Extend or exempt hosts via
  `WEBLENS_BROWSER_ADBLOCK_EXTRA_DOMAINS` / `WEBLENS_BROWSER_ADBLOCK_ALLOW_DOMAINS`.
  The live probe results above are a sample of public sites at one point in
  time (region, IP and site changes can alter responses), not a global guarantee.
- **The filter is not a security or anti-bot tool.** It never bypasses CAPTCHAs,
  challenge pages, allowlists, approvals, or the egress/SSRF policy.
- **Non-default ports** stay blocked by destination policy unless private
  networks are enabled.
- **Dashboard** is loopback-oriented and authenticated; it is not intended as an
  internet-facing multi-user console. The `weblens tray` local-access mode is
  loopback-only (refused on a non-loopback bind) and admits any same-origin
  browser navigation on that loopback port as the shared `default` tenant — the
  same trust level as a local MCP client connecting over loopback — so do not
  enable it on a machine where other local users or processes should not reach
  the default tenant. Cross-site pages, foreign `Origin`/Host and CSRF-less
  mutations are still refused.
- **Tray icon** is Windows-only and strictly opt-in; on other platforms
  `--tray` prints a clear "tray icon unavailable" message and the server keeps
  running normally with the live activity dashboard URL on stdout. Windows also
  refuses `Shell_NotifyIconW` with error 5 (access denied) when the process runs
  at a lower integrity level than the desktop shell. The validation shell ran at
  low integrity, so live icon registration, the balloon and the Windows 11
  overflow placement could not be observed end-to-end here; the drawn lens
  bitmap, tooltip text, balloon flags, `TaskbarCreated` re-add and the graceful
  fallback are pinned by the fake-`ctypes` tests in `tests/test_tray_desktop.py`,
  and a normal medium-integrity interactive desktop session can register the
  icon. The live activity feed is best-effort observability (in-memory,
  tenant-scoped, bounded, redacted) and has no dedicated mail/email tool;
  webmail steps appear as ordinary navigate/type/click/submit actions with a
  display-only `email` intent tag and filter chip.
- **Bandit on Python 3.14** hung at import inside the local project venv
  (observed twice, even with a writable `LOCALAPPDATA`); the identical
  `bandit -r src/weblens -ll -q` run via `py -3.13 -m bandit` (Bandit 1.9.4) in
  the clean Python 3.13 environment completes in seconds with exit 0. This is a
  local interpreter/tooling quirk; CI runs Bandit on a normal environment.
