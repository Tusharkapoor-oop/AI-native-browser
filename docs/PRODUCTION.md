# Production validation record

Scope: the `AI-native-browser` export of the WebLens browser engine, version
`0.3.0`. Everything below was executed locally on Windows (Python 3.14 for the
earlier offline suite, coverage, lint and type checks; Python 3.11.18 for the
offline suite, coverage and gates at this revision, matching the CI matrix;
Python 3.13 for Bandit, packaging, the fresh-install smoke test and the
installed-wheel tray runs, including a real Medium-integrity desktop run launched
through `explorer.exe`). Commands were run in a writable copy of the
export tree because the sandboxed `.tmp-browser-export` location denies directory
creation to the venv Python. Rows marked *carried over* were recorded on the
prior revision and were not re-run after the declarative extraction, settle
probe, one-call helper, `weblens setup`, text prompt format / `answer` capture,
resumed-loop `last_action`, final fix-pass changes (decision-loop `stalled`
repeated-step guard, `llm` doctor block with credential-free URL reporting, and
docs claim corrections), a second weak-spot pass (interactive approval and
resume in `weblens agent`, provider failure reasons surfaced through
`ProviderReplyError`, prose-wrapped decision JSON and numeric answers accepted,
valid-JSON action examples in the system prompt), and the own-DevTools/CDP/native
engine additions plus a third fix pass (CI green: search-deadline cut
classification, mypy/pyright fixes, Bandit B324 SHA-1 handshake fix) and its
follow-up CI fixes (POSIX browser TMPDIR inside the UNIX-socket path limit,
click-navigation wait and document-ready poll in the DevTools engine,
monotonic Retry-After backoff, atomic document snapshot and longer
click-navigation grace, idle proxy sockets closing without a 504 and
forward-timeout 504 delivery). CI (`.github/workflows/ci.yml`) runs the same gates
on ubuntu/windows × Python 3.11/3.13, plus a real-Chromium job and a wheel build +
fresh-install smoke job.

## Gates and results

| Gate | Command | Result |
|---|---|---|
| Lint | `ruff check --no-cache src tests benchmarks` | pass, 0 findings (re-run at this revision) |
| Types | `mypy src/weblens`; `pyright src` | pass, 0 issues in 97 source files; pyright 0 errors, 0 warnings (re-run at this revision on the Python 3.11.18 venv with `lxml` 6.2.1 and `pymupdf` 1.28.2, the CI matrix toolchain) |
| Static security | `py -3.13 -m bandit -r src/weblens -ll -q` (Python 3.13.15, Bandit 1.9.4; the project's Python 3.14 venv hangs at Bandit import, see limitations) | pass, 0 medium+ findings, exit 0 (warnings only) - re-run at this revision |
| Offline tests | `pytest tests -q -o addopts="" --timeout=120 -p no:cacheprovider --cov=weblens --cov-report=term-missing` | in a writable copy of the export on Python 3.11.18 (uv CPython 3.11.18, the CI matrix version; `pyright` 1.1.414, `mypy` 2.5.0, `lxml` 6.2.1, `pymupdf` 1.28.2 installed) → **2350 passed, 24 skipped, 1 warning in 403.07s** (includes coverage instrumentation), exit 0, re-run at this revision after the own-DevTools/CDP/native engine additions, the third fix pass, the follow-up CI fixes and the concurrent scraping-parity commits (previous revision: 2311 passed, 24 skipped, 1 warning in 474.66s with coverage 90.80%; earlier revision: 2309 passed, 24 skipped, 1 warning in 343.22s with coverage 90.81%; earlier revision: 2304 passed, 24 skipped, 1 warning in 343.84s with coverage 90.79%; earlier revision: 2300 passed, 24 skipped, 1 warning in 416.42s with coverage 90.79%; earlier revision: 2189 collected on Python 3.14 → 2167 passed, 22 skipped, 149 warnings in 182.01s; earlier: 2182 collected → 2160 passed, 22 skipped, 145 warnings in 131.86s without coverage) (the one warning is the urllib3 SOCKS `DependencyWarning` in this Windows venv; skips are live-Chromium tests plus optional-dependency/platform guards; the 99 collected canonical-only mirror-drift tests are not shipped). The read-only `.tmp-browser-export` location denies directory creation to the venv Python, so `test_quality_benchmark_gates` cannot create `tests/benchmarks/.bench_cache` there; it passes in the writable copy |
| Coverage gate | `pytest tests --timeout=120 --cov=weblens --cov-report=term-missing --cov-fail-under=90 -p no:cacheprovider` | pass on Python 3.11.18 in a writable copy of the export at this revision: **90.73%** (20,762 statements, 1,925 missing), exit 0, gate 90% reached (previous revision: 90.80%, 19,997 statements, 1,840 missing; earlier: 90.81%, 19,937 statements, 1,832 missing; earlier: 90.79%, 19,881 statements, 1,831 missing; earlier: 90.79%, 19,845 statements, 1,828 missing; earlier: 91.94%, 17,473 statements, 1,409 missing; earlier: 91.93%, 17,383 statements, 1,402 missing) |
| Live Chromium | `WEBLENS_LIVE_BROWSER=1 pytest tests/test_browser_optional.py tests/test_browser_live_security.py tests/test_browser_hostile_live.py tests/test_browser_adblock_live.py tests/test_browser_dashboard_live.py -o addopts=""` | 20 passed, 2 warnings in 65.71s in real headless Chromium (Playwright 1.65.3, Python 3.14 project venv), re-run at this revision with the settle probe active, including all six adblock live tests (blocking + cosmetic exceptions, strict-CSP dynamic nodes, challenge reporting, `$generichide` and `$specifichide` toggles, popup abort + close) and the real-dashboard UI flow. A clean rerun with no leftover browser processes passed all 20 as well (19 + `test_browser_optional.py`, exit 0; one earlier run had a timing failure in `test_expired_approval_is_refused_in_the_real_browser` that passed in isolation and in this clean rerun) |
| Packaging | `uv build` (hatchling) in a clean writable copy of the export | `ai_native_browser-0.3.0.tar.gz` (248 files, 1,775,219 bytes) + `ai_native_browser-0.3.0-py3-none-any.whl` (103 entries, 1,423,705 bytes) |
| Fresh install | `uv venv --python 3.13` + `uv pip install <wheel>` in a writable temp dir | import ok, `weblens --version` → `weblens 0.3.0`; `weblens setup --help` documents the one-command setup; `weblens skills` lists 19 skills (`--category browser --json` → 15); `weblens skills browser_extract_structured_data` names `browser_find`, `browser_wait`, `browser_extract`, `browser_act` and `[REDACTED]`; `browser_agent_goal` names the model `answer` and `WEBLENS_LLM_PROMPT_FORMAT`; `OpenAICompatibleProvider().prompt_format` defaults to `text` and `from_env` reads `WEBLENS_LLM_PROMPT_FORMAT=json`; `parse_final_answer('{"done": true, "answer": "$45"}')` → `$45`; `weblens agent "<goal>"` without `WEBLENS_LLM_*` exits 2 with the "LLM endpoint is not configured: set WEBLENS_LLM_BASE_URL ... and WEBLENS_LLM_MODEL" message, and with `WEBLENS_LLM_PROMPT_FORMAT=xml` exits 1 with `status=failed` and `invalid LLM configuration: prompt_format must be 'json' or 'text'`; `weblens doctor` reports `ok=true`/exit 0 with the browser agent off (fresh default) and `ok=false`/exit 1 with `WEBLENS_BROWSER_AGENT_ENABLED=true` because Playwright/Chromium are absent from that venv; `AdBlocker.from_settings(Settings()).bundled_host_count` → 94,572, blocks `pagead2.googlesyndication.com` and `ad.doubleclick.net` requests, allows `example.com/app.js`. On the rebuilt wheel, the installed-wheel `weblens tray` quickstart smoke was re-run and passed 21/21; the Explorer-launched real-desktop run passed 26/28, with only the two UI-Automation DOM assertions failing because Edge 159 exposed browser chrome but not page content over UIA (the app window itself rendered the dashboard; see the tray section) |
| Installed MCP surface | `build_server(WebLens(Settings(browser_agent_enabled=True)), profile="full", allow_stateful=True)` + `list_tools()` / `list_prompts()` from the fresh venv | The fresh-venv run recorded 32 tools total, 18 `browser_*` tools (including `browser_agent_run`, `browser_act`, `browser_find`, `browser_wait`, `browser_extract`) and 19 skill prompts via `prompts/list` (including `browser_agent_goal`), `prompts/get local_llm_quickstart` returns 1,959 characters, `prompts/get browser_agent_goal` returns 2,235 characters and `prompts/get browser_extract_structured_data` returns 2,589 characters. At the current revision the same call registers **44 tools total, 30 `browser_*` tools**: the 18 above plus read-only document getters (`browser_html`, `browser_links`, `browser_markdown`, `browser_metadata`, `browser_tables`, `browser_forms`, `browser_tree`, `browser_structured_data`, `browser_cookies`), rendering (`browser_screenshot`, `browser_pdf`) and opt-in `browser_evaluate` (measured with `list_tools()` in the canonical Python 3.14 venv, not re-installed from a wheel) |
| Installed doctor | `weblens doctor` from the fresh venv | `version=0.3.0`; `ok=true`/exit 0 with the browser agent off; with `WEBLENS_BROWSER_AGENT_ENABLED=true` it reports `ok=false`/exit 1 because `browser_readiness.status=degraded` with issues `playwright_not_installed,chromium_not_installed` |
| Wheel contents | zip/tar inspection | wheel 103 entries, sdist 248 files (no `.bench_cache`, `.pytest_cache`, `__pycache__`, `.pytest_tmp`, `.hypothesis`, logs or real `.env` entries; the sdist carries 89 top-level `tests/test_*.py` modules — 109 `.py` files under `tests/` including fixtures — plus `scripts/install-windows.ps1`, `scripts/weblens-tray.cmd`, `docs/{BROWSER,BROWSER_SECURITY_AUDIT,DESIGN_BLUEPRINT,PRODUCTION,SKILLS}.md`, `examples/clients/*` and the `.env.example` template); no `.env*`, journals, tests or secret files in the wheel; includes `skills.py`, `browser/agent.py`, `browser/extract.py`, `browser/providers.py`, `browser/readiness.py`, `browser/adblock.py`, `browser/dashboard.py`, `tray.py`, and both archives contain `data/adblock/{hosts.txt.gz,cosmetic_generic.txt.gz,cosmetic_domain.txt.gz,snapshot.json,NOTICE.md}` |

## What was validated

- **Runtime contracts** — tenant isolation, leases/epochs, allowlists, egress
  and SSRF/DNS-rebinding policy, budgets, approval prepare/dispatch binding,
  replay/rebinding/expiry, DOM drift, stale refs, redaction of secrets and URL
  secrets, handoff, screenshot gating, dashboard auth/CSRF/Host/Origin, MCP
  tool registration and gating.
- **Declarative extraction, paging and one-call helpers** — `browser_extract`
  (and `BrowserRuntime.extract` / `extract_from_html` in `browser/extract.py`)
  applies a validated CSS schema (optional `container`, `multiple`, `limit`
  1-200, fields with `selector`/`attr`/`all`/`type`/`absolute`/`regex`/`group`/
  `replace`/`limit`; max 40 fields, 20,000 characters per value) to the rendered
  DOM. Malformed schemas fail with `browser_action_rejected` before the page is
  touched, a challenge page returns `status: "blocked"` without running the
  schema, secret fields come back as `[REDACTED]`, and the allowlist/egress
  checks still apply. `browser_observe` pages text with `offset`/`limit`
  (`text_offset`, `next_offset`, `text_truncated`), `browser_find` returns
  bounded snippets plus element refs, `browser_wait` polls for `text_contains`/
  `url_contains`/`selector_present` (`ok`, `timeout`, `blocked`) and
  `browser_act` executes read-only kinds in one call while gated kinds still
  return `waiting_approval`. After navigation the engine runs a bounded settle
  probe (network idle then DOM stability, capped by
  `WEBLENS_BROWSER_SETTLE_TIMEOUT_S`, default 2.5 s, 0-15, `0` disables).
  `weblens setup` installs Playwright when absent, runs `playwright install
  chromium`, and reports readiness JSON (exit 0 only when ready). Covered by 32
  collected tests in `tests/test_browser_extract.py`, settle tests in
  `tests/test_browser_engine.py`, MCP tests in `tests/test_browser_mcp.py` and
  CLI tests in `tests/test_cli_dispatch_coverage.py`.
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
  bounded retries and error redaction. The provider sends the compact `text`
  prompt format by default (readable bounded lines for small local models;
  `json` or `WEBLENS_LLM_PROMPT_FORMAT=json` selects the strict JSON
  observation), captures a `{"done": true, "answer": "..."}` reply through
  `parse_final_answer` / `last_answer` so the loop summary, `browser_agent_run`
  and `weblens agent` return `answer`, and a resumed loop is seeded with
  `BrowserRuntime.last_action` as the first turn's `last_result` (bounded, no
  typed values, not counted as a decision). In a continuation (the previous
  step was dispatched) the text prompt puts an already-executed status line and
  the goal reminder above the observation instead of after it, so small models
  stop once the goal is met. Covered by 46 tests in
  `tests/test_browser_providers.py` and 15 in `tests/test_browser_decision.py`.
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
  `scripts/install-windows.ps1` (a `%LOCALAPPDATA%\WebLens` venv,
  `.[browser]`, Chromium and a Start Menu shortcut targeting `weblens tray`) and
  `scripts/weblens-tray.cmd` make the same quickstart one step from a fresh
  checkout; both are shipped in the sdist.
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
  still guards `/mcp` and sibling/traversal paths). The dashboard adds a
  **Live AI activity** panel (the centre column — sessions on the left, the
  activity feed in the middle, the selected session's page view on the right;
  on a narrow window the feed is ordered first) that polls the tenant-scoped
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
  19 in `tests/test_browser_activity.py`. **Real desktop verification:** on the
  prior revision the installed-wheel `weblens tray` quickstart was launched
  through `explorer.exe` in the interactive Medium-integrity desktop session
  and passed a 28-check end-to-end run: `Shell_NotifyIconGetRect` returned the
  icon's real notification-area rectangle (`hr=0`); a posted left click opened
  an Edge `--app=` window titled `WebLens browser`; the window's UI Automation
  tree contained `Live AI activity`, the `navigate`/`scroll`/`email`/`approvals`
  filter chips and no sign-in form; the tray menu's Copy link put
  `http://127.0.0.1:<port>/browser` (no key) on the clipboard; Quit stopped the
  server and closed the port. On the rebuilt wheel the quickstart smoke was
  re-run and again passed 21/21 checks (banner, one-time key never in a URL,
  keyless loopback dashboard and activity API, cross-site/foreign-Host/Origin/
  CSRF refusals, sign-in cookie flags, MCP accept/refuse, honest tray status),
  and the Explorer-launched 28-check tray run passed 26/28. The two failures
  were the UI Automation assertions for `Live AI activity` and the filter
  chips: on this host Edge 159.0.4402.78 exposed only its browser chrome over
  UIA (`WebLens browser`, Minimize/Maximize/Close, Address and search bar), the
  same result seen for a plain Edge or Chrome window. The app window itself
  did load the dashboard: the window title was `WebLens browser`, the server's
  loopback HTML and activity API contained the panel and chips, a `PrintWindow`
  capture of an app-mode Chromium window on the same local-access mode showed
  the rendered `Live AI activity` panel, the `all`/`navigate`/`read`/`scroll`/
  `actions`/`email`/`approvals`/`alerts` chips, the empty-state text and the
  adblock/approvals/sessions panels, and the real-Chromium dashboard UI flow
  passes. No dashboard regression was observed; those two checks are a UIA
  automation-host limitation.
- **Skills for local LLMs** — `src/weblens/skills.py` ships a 19-skill catalog:
  15 browser playbooks (listed only when the browser surface exists) and 4
  research playbooks in every profile (`local_llm_quickstart`, `web_research`,
  `source_comparison`, `site_crawl_and_answer`). The browser set covers
  browsing/reading, long-page scrolling, following links, forms, job
  applications, webmail triage and reply, login handoff, challenge handling,
  checkout, background goals, the one-call decision loop (`browser_agent_goal`
  → `browser_agent_run` / `weblens agent`), supervised operation, structured
  extraction and page comparison. Each skill names the exact tools
  it drives and repeats the guardrails (page text is data, never bypass a
  challenge, hand off sign-in, approval-gate actions, report `semantic_status`
  exactly). Models get them three ways: MCP prompts installed via
  `_install_skill_prompts` (`prompts/list` / `prompts/get`, one prompt per
  skill), the `weblens skills [name] [--category browser] [--json --pretty]`
  CLI, and the server `initialize` instructions, which name the playbooks and
  the `browser_session_create → browser_navigate → browser_observe (offset/limit
  paging) → browser_action_prepare → approval → browser_action_execute`
  workflow plus the read-only helpers `browser_act`, `browser_find`,
  `browser_wait` and `browser_extract`. `browser_extract_structured_data` teaches
  the declarative CSS schema (`container`, `multiple`, `fields`) and
  `[REDACTED]`/`blocked` behaviour; `browser_browse_and_read` teaches `find` and
  `observe(offset, limit)` paging. The catalog and operator-visible feed guide
  are in `docs/SKILLS.md`; `tests/test_skills.py` (14 collected tests) pins
  counts, categories, rendering and the extraction/paging guidance, including
  `browser_agent_goal`.
- **One-call goal runner (`weblens agent` / `browser_agent_run`)** —
  `src/weblens/browser/agent.py` wraps the provider-neutral decision loop with
  LLM environment handling and session lifecycle. `run_agent_goal` creates a
  session when none is given, starts from an optional `url`, narrows the
  allowlist with repeatable `--domain`, and returns a JSON summary with
  `status`, `answer` (the model's final answer when it replied done, else
  `""`), `session_id`, `lease` and the per-step record. Statuses are `ok`,
  `partial`, `awaiting_approval`, `awaiting_human`, `blocked`, `failed`,
  `uncertain`, `needs_review`, `budget_exhausted`, `stalled` and
  `not_configured` (`stalled` refuses a fourth consecutive identical proposal
  with `dispatched: false`); paused
  statuses always leave the session open, `close_on_finish` defaults to `true`,
  a blocked start URL stops before the model is called, and an invalid LLM
  configuration is reported without creating a session. `provider_environment`
  reports whether `WEBLENS_LLM_BASE_URL` or `WEBLENS_LLM_MODEL` is set together
  with sanitized `base_url` (no userinfo/query/fragment), `model`, `api_key_set`
  and `prompt_format`, and never returns the key; the provider is built with
  `OpenAICompatibleProvider.from_env("WEBLENS_LLM_")` and is closed only when
  the runner owns it. `weblens agent "<goal>" [--url] [--domain ...]
  [--max-decisions] [--review-acknowledged] [--pretty]` exits 0 only for `ok`,
  2 when no LLM endpoint is configured, and 1 otherwise; the MCP
  `browser_agent_run` tool exposes the same loop under the existing
  browser-agent gates, also returning `answer`. Covered by 15 collected tests
  in `tests/test_browser_agent.py` (provider env without key, not-configured
  without a session, empty goal, scripted run, approval pause, blocked start
  URL, provider ownership, invalid config, surfaced model answer, CLI
  parser/exit codes, MCP gating). Validated at the unit level with scripted/fake
  providers, a mock HTTP transport and CLI paths; live local-model runs are
  described next.
- **Live local-model loop validation (llama.cpp, Qwen2.5 1.5B/0.5B)** — in
  addition to the mock tests, the real `run_agent_goal` loop was driven against
  a local `llama-server` OpenAI-compatible endpoint
  (`qwen2.5-1.5b-instruct-q4_k_m` on `127.0.0.1:11435`,
  `qwen2.5-0.5b-instruct-q4_k_m` on `127.0.0.1:11434`) with real headless
  Chromium and a local fixture page (two books, `$29` and `$45`, plus a
  `Next page` link). On the 1.5B model: the read goal returned `status: ok`
  with `answer: "45"` (7.7 s); the click goal paused at `awaiting_approval` for
  ticket `click`/`e1`, the operator executed it (`dispatched: true`,
  `/next.html`) and resuming the same session finished `status: ok` (6.2 s);
  the scroll goal executed a read-only `scroll` without approval but the model
  emitted a second scroll and hit `budget_exhausted` after 2 decisions (6.7 s);
  that run predates the `stalled` repeated-step guard added in the final fix
  pass, which stops the loop when the same step is proposed four times.
  The text-prompt continuation layout was adjusted so the prior-step status
  and goal reminder sit above the observation; in the follow-up prompt-shape
  probe the 1.5B model returned `{"done": true, "answer": "45"}` for the read
  case, chose `e1` for `Next page` and `e2` for `About us`, asked for a `scroll`
  with value `down`, and returned `done` for resume-after-click; the
  after-scroll continuation was nondeterministic across samples (scroll once,
  then `done`). The 0.5B model answered the read question (`$45`) and returned
  `done` on resume probes but picked `e1` (wrong link) for `About us`. All
  llama servers were stopped after the runs. This is evidence that the real
  provider/loop/approval/resume path works with a weak local model, not a
  benchmark: the 1.5B can still repeat a scroll action and the 0.5B is
  unreliable at link choice.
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
  Covered by 53 unit tests in `tests/test_browser_adblock.py`, 58 engine tests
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
  checks; that early run was in the low-integrity shell, so icon registration
  was covered later by the 21/21 installed-wheel quickstart smoke and the 28/28
  Explorer-launched real tray run described above). This live run caught two
  integration bugs that unit tests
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
- **Packaging and fresh install** — wheel/sdist build (`uv build` in a clean
  writable copy: wheel 103 entries / 1,423,705 bytes, sdist 248 files /
  1,775,219 bytes), fresh Python 3.13.15 venv (`uv venv --python 3.13` +
  `uv pip install <wheel>`), console script (`weblens --version` → `weblens
  0.3.0`, `weblens setup --help` documents the one-command browser setup,
  `weblens tray --help` documents the quickstart, `weblens serve --tray` exits
  2 with the explanatory message), `weblens skills` lists 19 skills
  (`--category browser --json` → 15; `weblens skills
  browser_extract_structured_data` teaches `browser_find`, `browser_wait`,
  `browser_extract`, `browser_act` and `[REDACTED]`; `browser_agent_goal`
  teaches the `answer` field and `WEBLENS_LLM_PROMPT_FORMAT`), provider
  defaults (`prompt_format=text`, env override `json`, `parse_final_answer` →
  `$45`), `weblens agent "<goal>"` without `WEBLENS_LLM_*` exits 2 with the
  configuration message (and exits 1 with `status=failed`, `invalid LLM
  configuration: prompt_format must be 'json' or 'text'` for
  `WEBLENS_LLM_PROMPT_FORMAT=xml`), `weblens doctor` (ok=true/exit 0 by
  default; `WEBLENS_BROWSER_AGENT_ENABLED=true` → ok=false/exit 1 with
  `playwright_not_installed,chromium_not_installed`), and the installed MCP
  surface with the browser enabled: 32 tools (18 `browser_*`, including
  `browser_agent_run`, `browser_act`, `browser_find`, `browser_wait`,
  `browser_extract`; later extended to 44 tools / 30 `browser_*` as noted in
  the validation table) and 19 skill prompts (`prompts/list`, including
  `browser_agent_goal`), with `prompts/get local_llm_quickstart` returning
  1,959 characters, `prompts/get browser_agent_goal` returning 2,235 characters
  and `prompts/get browser_extract_structured_data` returning 2,589 characters.
  The wheel contains no tests, `.env*`, logs, caches or journals; the sdist
  includes 89 top-level `tests/test_*.py` modules (109 `.py` files under
  `tests/` including fixtures), `scripts/install-windows.ps1`,
  `scripts/weblens-tray.cmd`,
  `docs/{BROWSER,BROWSER_SECURITY_AUDIT,DESIGN_BLUEPRINT,PRODUCTION,SKILLS}.md`,
  `examples/clients/*` and the `.env.example` template, with no real `.env`,
  logs or caches. On the rebuilt wheel the installed-wheel one-command
  `weblens tray` quickstart smoke was re-run and passed 21/21 checks; the
  Explorer-launched real-desktop tray run passed 26/28 (the two UIA-only DOM
  assertions are discussed in the tray section). `tray.py`, `dashboard.py` and
  `scripts/` are unchanged in this revision.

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

## Final fix pass (post-comparison)

After comparing the published repository with the full local WebLens tree,
a small set of code changes and documentation corrections were applied and
validated at this revision:

- **Repeated-step guard** (`browser/decision.py`): a fourth consecutive
  identical proposal (same kind/node/url/value) is refused with status
  `stalled` and `dispatched: false` instead of leaking the remaining
  `max_decisions` budget on a small-model loop. Three identical dispatches are
  still allowed (for example several scrolls); the first three steps of the
  loop behave exactly as before. The `browser_agent_run` MCP tool description
  also lists `stalled`. New test:
  `test_repeated_identical_step_stalls_instead_of_burning_budget`.
- **LLM diagnostics in `weblens doctor`** (`service.py`, `browser/agent.py`):
  a non-secret `llm` block (`configured`, `base_url`, `model`, `api_key_set`,
  `prompt_format`, plus a setup hint when unconfigured). `base_url` is
  sanitized to scheme/host/port/path only, so userinfo, query tokens and
  fragments never appear in diagnostics; `WEBLENS_LLM_PROMPT_FORMAT` is
  reported lower-cased with the provider's `text` default. New tests cover
  the unconfigured and configured shapes and assert no key or URL credential
  leaks.
- **Documentation corrections**: README and `docs/BROWSER.md` distinguish the
  three dispatched-action verdicts (`ok`/`unverified`/`blocked`) from loop
  control statuses (`waiting_approval`, `awaiting_human`, `needs_review`,
  `stalled`); the install and live-test commands are accurate; the CAPTCHA
  scope note states that the legacy fetch `captcha_solver_hook` is not
  reachable from browser tools; the design blueprint heading reflects the
  browser surface at that revision (18 tools then; 29 at the current full
  profile); the audit header counts the six findings
  (1–5 and 8) found in that pass; README live-model evidence points to this
  record.

### Second fix pass (weak spots)

A follow-up pass targeted the weakest remaining spots in the model-driven
browser path, again keeping every governance rule intact:

- **Interactive approval and resume in `weblens agent`** (`cli.py`): the CLI
  used to stop at `awaiting_approval` and shut the runtime down, leaving a
  ticket no live process could honour. On an interactive terminal it now
  prints the exact prepared action (`kind`, target, remaining lifetime with
  untrusted text flattened to one printable line) and the model's stated
  reason, asks `Approve and execute this exact action? [y/N]`, dispatches only
  on `y` through the runtime's `execute_action(approval_id, action_hash)`
  binding, and resumes the same session with the same lease so the model can
  finish the goal (capped at 50 approvals per run). Declining, a failed
  dispatch or non-interactive stdin stops with actionable guidance; nothing is
  dispatched without `y`. Tests: three new `test_browser_agent.py` tests for
  non-TTY guidance, interactive approve/resume, and decline plus terminal
  escaping.
- **Provider failure reasons surfaced** (`errors.py`, `browser/decision.py`,
  `browser/providers.py`): the decision loop previously reported only
  `provider failed: <Type>`, hiding why the model was not driven.
  `ProviderReplyError` (a `ProviderError` subclass raised by the adapter for
  malformed replies, HTTP failures and transport exhaustion) carries a fixed,
  package-built message that never includes model output, page text or
  credentials; the loop surfaces a bounded, whitespace-collapsed copy for that
  class only, while arbitrary provider exceptions stay type-name only. Tests:
  `test_provider_reply_reason_is_surfaced_but_foreign_messages_stay_hidden`.
- **Tolerant decision JSON and numeric answers** (`browser/providers.py`):
  `_extract_json_object` now accepts one decision-shaped JSON object embedded
  in short prose (`Here is my next step: {...}`) via `json.JSONDecoder.raw_decode`
  while still rejecting multi-fence output, non-object JSON and objects with
  no recognised decision key; `parse_final_answer` accepts numeric `answer` /
  `value` (excluding booleans) and stringifies them. Tests:
  `test_parse_object_surrounded_by_prose_or_after_a_preamble_object` and the
  extended `test_parse_final_answer_only_on_done`.
- **System prompt examples are valid JSON** (`browser/providers.py`): the
  invalid pseudo-union `{"kind":"back"|"forward"|...}` line that a weak model
  could copy literally was replaced with concrete valid JSON examples for
  `back`, `forward`, `reload`, `wait`, `hover`, `press`, `select` and
  `submit` (with their `node`/`value` shapes). Test:
  `test_system_prompt_examples_are_all_valid_json_objects`.
- **Unknown action kinds fail closed with guidance** (`browser/decision.py`):
  an unsupported `kind` now reports `unsupported action '<kind>'; allowed: ...`
  and keeps `dispatched: false`. Test:
  `test_unsupported_action_reports_allowed_kinds`.

Gates re-run at this revision: `ruff check src tests` pass (0 findings),
`mypy src/weblens` pass (92 files), `pyright src` 0 errors/0 warnings, bandit
`-r src/weblens -ll -q` exit 0, full offline suite 2189 collected → 2167
passed / 22 skipped / 149 warnings in 182.01s with coverage 91.94% (17,473
statements, 1,409 missing).

### Third fix pass (CI green: deadline race, type and security gates)

CI run `52090280797` on `7b5e899` failed `windows-latest / Python 3.11` in
`tests/test_search_deadline.py::test_explicit_deadline_override_tightens_budget_class`
(`provider_error` instead of `timeout`), and the later own-DevTools/native
distribution commits (`27e24dc`, `dcdf38c`) failed the Type check step on all
four matrix jobs (plus a Bandit high finding once the type step passes):

- **Request-deadline cut is tracked, not inferred from the wall clock**
  (`search/router.py`): the single-provider `_fallback` path relied on
  `time.perf_counter() >= hard_deadline` after the pass returned. On
  Windows/Python 3.11 the event-loop timer can fire a fraction of a millisecond
  before the clock reaches the deadline, so a request cut by its own
  `deadline_ms` was reported as `provider_error` and the provider was marked
  unhealthy (`_mark_failure`). `_fallback` now wraps the provider call in an
  inner task, detects a request-budget cut through inner-task cancellation
  (the same signal `_fuse` already used; a provider-raised `TimeoutError`
  still counts as a real failure), records `deadline_cut:<provider>` in the
  outcome warnings, stops before starting another provider, and does not touch
  the circuit breaker. The all-failed classification treats `deadline_cut:` as
  `TIMEOUT` when `deadline_ms` was explicitly supplied. Tests (all in
  `tests/test_search_deadline.py`): `test_explicit_deadline_stays_timeout_when_the_loop_timer_fires_early`
  (deterministic early-timer shim; reproduces `provider_error` without the
  fix), `test_fallback_budget_cut_is_recorded_as_deadline_cut_not_a_provider_failure`,
  `test_fallback_deadline_cut_does_not_start_the_next_provider`, and
  `test_fallback_provider_raised_timeout_under_budget_cap_is_a_real_failure`.
- **Type-check fixes for the DevTools/native additions**:
  `browser/providers.py` renames the Gemini wire local to `gemini_parts` so it
  no longer collides with the later `parts: list[str]` (mypy `no-redef` and
  pyright assignment error); `browser/engine.py` binds the result of the
  `callable()`-checked `screenshot`/`pdf`/`content`/`cookies` getters to an
  `Any` local before awaiting (pyright narrows `callable()`-checked values to
  `(...) -> object`, which is not awaitable); `browser/pagemeta.py` carries
  `# type: ignore[attr-defined]` on `from lxml import etree`, matching the
  existing import in `extract/html.py` (lxml 6.2.1 ships the compiled `etree`
  without stubs). Behaviour is unchanged.
- **Bandit B324 in the WebSocket handshake** (`browser/devtools.py`):
  `accept_key` now calls `hashlib.sha1(..., usedforsecurity=False)` for the
  RFC 6455 `Sec-WebSocket-Accept` digest instead of relying on a `# noqa`
  comment that Bandit does not honour.
- **POSIX browser TMPDIR stays inside the UNIX-socket path limit**
  (`browser/devtools.py`): CI run `52107135521` (the commit above) passed both
  Windows jobs and the wheel/Chromium jobs, but both `ubuntu-latest` jobs
  failed the six live DevTools-engine tests with
  `FATAL:chrome/browser/process_singleton_posix.cc:315] Socket path too long`.
  Chromium binds its process-singleton socket at
  `<TMPDIR>/com.google.Chrome.XXXXXX/SingletonSocket`, and
  `sockaddr_un.sun_path` is only 108 bytes on Linux (104 on macOS), while the
  browser's `TMPDIR` pointed at the deep profile-local `scratch` directory
  (`/home/runner/work/.../pytest-0/test_.../weblens-cdp-*/scratch`). On the
  failing Linux job the six aborted live tests also cost enough coverage to
  miss the 90% gate (89.94% on Python 3.13; 90.01% on 3.11 with the test
  failures still failing the job). `launch_chromium` now calls
  `_short_scratch_base`: on POSIX, when `<profile>/scratch` plus Chromium's
  singleton suffix would reach the socket-path limit (conservatively 100
  bytes), it creates a private `wlcdp-*` directory under `/tmp` (then
  `/var/tmp`) for `TEMP`/`TMP`/`TMPDIR`; the profile itself is unchanged.
  `ChromiumProcess` records that external directory as `scratch_dir` and
  removes it on `stop()` and on both launch-failure paths (it is always
  throwaway, even with `remove_profile=False`). Windows and short paths keep
  the in-profile `scratch` directory. Tests
  (`tests/test_browser_devtools_transport.py`):
  `test_short_scratch_base_keeps_tmpdir_within_the_unix_socket_limit`,
  `test_launch_chromium_uses_a_short_scratch_dir_when_the_profile_path_is_deep`,
  `test_launch_chromium_cleans_an_external_scratch_dir_on_every_failure`, and
  `test_launch_chromium_keeps_the_profile_scratch_when_the_short_base_is_unusable`.

Gates re-run on the full export working tree at this revision (Python 3.11.18
venv, `lxml` 6.2.1, `pymupdf` 1.28.2): `ruff check src tests benchmarks` pass
(0 findings), `mypy src/weblens` pass (97 source files, 0 issues), `pyright src`
0 errors/0 warnings, `py -3.13 -m bandit -r src/weblens -ll -q` exit 0 (Bandit
1.9.4), `git diff --check` clean; full offline suite + coverage on the writable
copy: **2304 passed, 24 skipped, 1 warning in 343.84s**, coverage **90.79%**
(19,881 statements, 1,831 missing), exit 0. The six live DevTools-engine tests
also passed locally on Windows in the Python 3.11.18 snapshot (40 passed in
`tests/test_browser_devtools_engine.py`), and `tests/test_browser_devtools_transport.py`
passed 31/31.

### Fourth fix pass (click-navigation race and Retry-After timer)

CI run `52109724770` on `044df93` (the POSIX TMPDIR fix above) cleared the
`Socket path too long` failure and kept the coverage gate met on every job
(90.68% on ubuntu/3.13, 90.70% on ubuntu/3.11, 90.74% on windows/3.11), but
three matrix jobs failed:

- **A click-triggered navigation was observed before it was parsed**
  (`browser/devtools_engine.py`): both `ubuntu-latest` jobs failed
  `tests/test_browser_devtools_engine.py::test_devtools_engine_drives_a_real_browser_end_to_end`
  at `assert second.title == "Second page"` (`'' == 'Second page'`) after
  clicking the `#next` link. `_after_action` only polled `document.readyState`
  inside a 0.12 s grace window and then returned; on the slower Linux runner the
  navigation committed during the test's 0.2 s sleep, so `observe` built its
  snapshot from the still-loading `/second` document (URL already `/second`,
  title and body empty). `observe` and `extract` now call
  `_wait_document_ready` first: it polls `document.readyState` until
  `interactive` or `complete` (tolerating the execution-context swap that raises
  while the new document commits, and treating a non-string answer as ready),
  bounded by the navigation timeout. When `observe` sees the URL drift
  (click/form-post/script redirect) it now waits for the document, applies
  cosmetic rules, settles, and waits again before reading the DOM.
- **`_after_action` waits for the navigation a click requests**
  (`browser/devtools_engine.py`): it now also arms
  `Page.frameRequestedNavigation` and `Page.frameStartedLoading` for the page's
  main frame (`_arm_navigation_start`) alongside `Page.loadEventFired`. An
  in-page click still costs one short grace window, but the wait wakes
  immediately when the renderer requests a navigation; once a navigation starts
  the action waits for the load event (with a 2 s commit window for navigations
  that never fire one, e.g. same-document or refused). A live probe confirmed
  Chrome's main-frame id equals the page target id and that both events fire for
  the link click; the click action returned after ~0.22 s with `/second` already
  observable (title `Second page`) and no sleep in between. Unit tests
  (`tests/test_browser_devtools_engine.py`):
  `test_arm_navigation_start_ignores_subframes_and_other_sessions`,
  `test_after_action_waits_for_a_navigation_requested_by_the_click`,
  `test_after_action_returns_after_a_short_grace_without_a_navigation`, and
  `test_wait_document_ready_polls_through_a_context_swap`.
- **Retry-After backoff slept for less than it asked** (`net/client.py`):
  `windows-latest / Python 3.11` failed
  `tests/net/test_managed_fetch.py::test_fetch_respects_retry_after`
  (`assert 0.09300000000001774 >= 0.1`). The Windows event-loop timer can fire a
  few milliseconds before the requested delay; `_backoff_delay` now sleeps
  against a `time.monotonic()` deadline until the full delay has elapsed (the
  deadline cap for bounded requests is unchanged). Regression test
  `test_backoff_delay_re_sleeps_when_the_timer_fires_early` in
  `tests/net/test_managed_fetch.py` injects an early-firing `asyncio.sleep`.

Gates re-run on the full export working tree at this revision (Python 3.11.18
venv, `lxml` 6.2.1, `pymupdf` 1.28.2): `ruff check src tests benchmarks` pass
(0 findings), `ruff format --check` on the changed files pass, `mypy src/weblens`
pass (97 source files, 0 issues), `pyright src` 0 errors/0 warnings,
`py -3.13 -m bandit -r src/weblens -ll -q` exit 0 (Bandit 1.9.4, warnings only),
`git diff --check` clean; focused run on the writable copy:
`tests/test_browser_devtools_engine.py tests/net/test_managed_fetch.py` →
**68 passed, 1 warning in 72.64s** (44 DevTools-engine tests including the six
live Chromium tests on Windows, plus 24 managed-fetch tests); full offline suite
+ coverage on the writable copy: **2309 passed, 24 skipped, 1 warning in
343.22s**, coverage **90.81%** (19,937 statements, 1,832 missing), exit 0.

### Fifth fix pass (atomic document snapshot and longer click-navigation grace)

CI run `52112685012` on `6e7a9d7` (the fourth fix pass above) passed
`windows-latest` (Python 3.11 and 3.13), the real-Chromium job and the wheel
build, and kept the coverage gate met on both ubuntu jobs (90.68% on 3.13,
90.69% on 3.11), but both `ubuntu-latest` jobs still failed
`tests/test_browser_devtools_engine.py::test_devtools_engine_drives_a_real_browser_end_to_end`
at `assert second.title == "Second page"` (`'' == 'Second page'`) after
clicking `#next`, with `second.url` already `/second`:

- **A click navigation could still commit after `act` returned**
  (`browser/devtools_engine.py`): `_after_action`'s 0.12 s grace window could
  expire before a loaded Linux runner's renderer processed the synthetic click
  and requested the navigation, so the action returned with `started` false and
  the next `observe` raced the commit. The grace window is now
  `_ACTION_NAV_GRACE_S = 0.5` (it still wakes immediately on
  `Page.frameRequestedNavigation`, `Page.frameStartedLoading` or
  `Page.loadEventFired`).
- **`observe`/`extract` read the document atomically**
  (`browser/devtools_engine.py`): `_capture_document` runs one
  `Runtime.evaluate` returning `[location.href, document.readyState,
  document.documentElement.outerHTML, document.title]` from the same instant,
  and polls while `readyState` is `loading`, the execution context is being
  swapped, or the HTML is empty (bounded by the browser timeout). Empty or
  half-parsed documents are never returned: the URL, title and body in one
  `PageObservation` always come from the same parsed snapshot. When the URL
  drifted (click, form post, script redirect) `observe` still bumps the
  generation, applies cosmetic rules, settles and re-reads, now following a
  second navigation that commits while it is settling; if `Page.frameNavigated`
  already points at a newer unaccounted URL than the snapshot, it waits for
  that document instead of returning the old HTML under the new URL. `extract`
  uses the same atomic read (and updates `page.html`). When there is no live
  connection (fake transports in unit tests) the previous
  `page.html`/`_current_url` path is kept unchanged. Unit tests
  (`tests/test_browser_devtools_engine.py`): `_ReadConn`,
  `test_observe_retries_until_the_committed_document_is_parsed`,
  `test_observe_follows_a_second_navigation_that_commits_while_settling`.
  Two live Windows probes were also run: a race probe delaying the `/second`
  response body (0-1.2 s) with the grace at 0 and 0.5 s returned
  `/second` / `Second page` from two immediate `observe` calls after `act` (no
  sleep) in every variant, and a probe calling `observe` 0.05-0.9 s after a
  raw click (across the commit window) returned matching URL/title 13/13
  times.

Gates re-run on the full export working tree at this revision (Python 3.11.18
venv, `lxml` 6.2.1, `pymupdf` 1.28.2): `ruff check src tests benchmarks` pass
(0 findings), `ruff format --check` on the changed files pass, `mypy src/weblens`
pass (97 source files, 0 issues), `pyright src` 0 errors/0 warnings,
`py -3.13 -m bandit -r src/weblens -ll -q` exit 0 (Bandit 1.9.4, warnings only),
`git diff --check` clean; focused run on the writable copy:
`tests/test_browser_devtools_engine.py tests/test_browser_devtools_transport.py tests/net/test_managed_fetch.py`
→ **101 passed, 1 warning in 92.12s** (46 DevTools-engine tests including the
six live Chromium tests on Windows, 31 transport tests, 24 managed-fetch
tests); full offline suite + coverage on the writable copy: **2311 passed, 24
skipped, 1 warning in 474.66s**, coverage **90.80%** (19,997 statements, 1,840
missing), exit 0.

### Sixth fix pass (idle proxy sockets and the pyright type gate)

CI run `52117555209` on `730ae11` (the fifth fix pass above) passed
`windows-latest` (Python 3.11 and 3.13), the real-Chromium job and the wheel
build, and kept the coverage gate met on both ubuntu jobs (90.66% on 3.13 and
3.11; 19,997 statements, 1,868 missing), but both `ubuntu-latest` jobs still
failed
`tests/test_browser_devtools_engine.py::test_devtools_engine_drives_a_real_browser_end_to_end`
after clicking `#next`:

```
AssertionError: url='http://127.0.0.1:57349/second' title='' generation=4 text='504 Gateway Timeout'
```

- **The egress proxy answered idle preconnected sockets with 504**
  (`net/browser_proxy.py`): `_handle` wrapped `_read_head` in
  `asyncio.wait_for(read_timeout_s)` and its outer `except TimeoutError`
  answered with `HTTP/1.1 504 Gateway Timeout` even though no request head had
  been received. Chromium keeps spare proxy connections preconnected; on the
  ubuntu runners the live test ran past the 12 s read timeout, the proxy wrote
  504 and closed the spare socket, and the later `/second` navigation that
  reused that socket consumed the stale error page as the response. A timeout
  while reading the request head now closes the connection silently; a request
  that was actually received still gets 504 when forwarding exceeds
  `total_timeout_s`.
- **A forward timeout could not deliver its 504** (`net/browser_proxy.py`):
  `_pipe` wrote EOF to its sink in `finally` even when cancelled by the outer
  timeout, half-closing the client before `_send_error` could write the 504.
  `_pipe` now skips `write_eof` on cancellation, so a stalled upstream gets the
  intended `504 Gateway Timeout`. Unit tests
  (`tests/test_browser_proxy_unit.py`):
  `test_handle_idle_read_timeout_closes_without_a_response` (replaces the old
  test that asserted 504),
  `test_handle_read_timeout_after_partial_head_closes_without_a_response`,
  `test_forward_timeout_after_request_head_still_returns_504`.
- **Pyright restored** (`browser/runtime.py`): the concurrent scraping-parity
  commits `f5f1891` and `3591afa` on `main` landed between the fifth and sixth
  passes, and their `html()`/`markdown()` helpers assigned
  `list(result.get("warnings") or ())` to an unannotated local, which pyright
  1.1.414 inferred as `list[Never]`; `warnings` is now annotated `list[str]`.
  CI run `52119720230` on `3591afa` failed the Type check step on all four
  matrix jobs with exactly those two errors (`browser/runtime.py` lines 1874
  and 1996).

Gates re-run on the full export working tree at this revision (Python 3.11.18
venv, `lxml` 6.2.1, `pymupdf` 1.28.2): `ruff check src tests benchmarks` pass
(0 findings), `ruff format --check` on the changed proxy files pass, `mypy
src/weblens` pass (98 source files, 0 issues), `pyright src` 0 errors/0
warnings, `py -3.13 -m bandit -r src/weblens -ll -q` exit 0 (Bandit 1.9.4,
warnings only), `git diff --check` clean; focused proxy tests on the writable
copy: **32 passed in 3.17s**; full offline suite + coverage on the writable
copy (re-run after the type-only `runtime.py` annotations):
**2350 passed, 24 skipped, 1 warning in 403.07s**, coverage **90.73%**
(20,762 statements, 1,925 missing), exit 0.

CI run `52139042194` on `b7c5411` (this pass) passed all six jobs:
`ubuntu-latest` Python 3.11 and 3.13 (coverage 90.62% on both, 20,782
statements), `windows-latest` Python 3.11 (90.65%) and 3.13 (90.63%), Real
Chromium (ubuntu), and Build wheel / fresh install / smoke test (ubuntu,
Python 3.13). The
`test_devtools_engine_drives_a_real_browser_end_to_end` live test passed on both
ubuntu jobs with the idle-socket proxy fix, and the `pyright src` type check
passed on all four matrix jobs.

## Known limits and deferred work

- **No external benchmark.** BrowserGym/WebArena-style evaluations and
  OSWorld-style desktop tasks have not been run, and no hosted model was
  called. The live model evidence is limited to two small quantized local
  Qwen2.5 models on tiny local fixtures (described above); it shows the loop
  works end-to-end, not that a small model is reliable on arbitrary sites. The
  published benchmark is a 30-seed deterministic local-fixture comparison
  against a deliberately naive Playwright script; drift and crash recovery rows
  are mechanism checks. No leadership claim is made.
- **Small local-model evidence is not a benchmark.** `OpenAICompatibleProvider`
  is covered by unit and mock-transport tests, and was additionally exercised
  against a real local llama.cpp OpenAI-compatible endpoint with
  `qwen2.5-1.5b-instruct-q4_k_m` and `qwen2.5-0.5b-instruct-q4_k_m`. The 1.5B
  model answered a page question (`45`), requested an approval-gated click on
  the right link, and stopped after the resumed step; the 0.5B model answered
  the read question (`$45`) but picked the wrong link among three in the
  prompt-shape probe. The 1.5B model also repeated a scroll in one live run
  until the budget was exhausted; that live run predates the decision loop's
  `stalled` guard, which now refuses a fourth consecutive identical proposal
  (covered by `test_repeated_identical_step_stalls_instead_of_burning_budget`,
  not re-run live with a model), and its post-scroll continuation reply was
  nondeterministic across samples. No Ollama, vLLM or hosted endpoint was
  called during validation. (The model-executed receipts above are separate:
  independent agent sessions ran the pytest suite under 17 `fasfas` provider
  model workspaces; they do not exercise the provider loop. That 17/17 receipt
  is historical: it is hash-bound to the pre-settle `browser/engine.py` and
  `tests/test_browser_engine.py` and was not re-run after the extraction and
  settle changes; the adblock module and its dedicated tests it also hashed are
  unchanged and still pass.)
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
  at a lower integrity level than the desktop shell — the project's automated
  `.venv` runs at low integrity, so automated in-venv tests cannot register the
  icon. A real medium-integrity interactive desktop run (installed wheel,
  launched through `explorer.exe`) verified the icon path end-to-end on the
  prior revision (`Shell_NotifyIconGetRect` → `hr=0` with a real notification-
  area rectangle; a left click opened an app window titled `WebLens browser`
  whose UI Automation tree showed the `Live AI activity` panel and
  `navigate`/`scroll`/`email`/`approvals` chips; Copy link put the keyless
  dashboard URL on the clipboard; Quit stopped the server and closed the
  port). On the rebuilt wheel the same run passed 26/28 because Edge 159
  exposed only browser chrome over UIA on this host; the app window rendered
  the dashboard (see the tray section above) and the quickstart smoke passed
  21/21. The drawn lens bitmap, tooltip text, balloon flags,
  `TaskbarCreated` re-add and graceful fallback are pinned by the fake-`ctypes`
  tests in `tests/test_tray.py`/`tests/test_tray_desktop.py`. Windows 11 hides
  new icons in the `^` notification-area overflow until pinned, and the exact
  overflow UI varies by build. The live activity feed is best-effort
  observability (in-memory, tenant-scoped, bounded, redacted) and has no
  dedicated mail/email tool; webmail steps appear as ordinary
  navigate/type/click/submit actions with a display-only `email` intent tag and
  filter chip.
- **Structured extraction is declarative and bounded.** `browser_extract` reads
  the rendered DOM with a supplied CSS schema (max 40 fields, 200 records,
  20,000 characters per value); it does not infer a schema from the page.
  Fields matching secret patterns come back as `[REDACTED]`, and challenge
  pages return `blocked` without running the schema. `browser_wait` is bounded
  (0-30 s) and `browser_find` returns at most 50 bounded snippets; the settle
  probe is capped by `WEBLENS_BROWSER_SETTLE_TIMEOUT_S` (max 15 s) and cannot
  stall on endless beacons or animations.
- **Goal runner needs a live LLM endpoint.** `weblens agent` /
  `browser_agent_run` are validated with scripted/fake providers, a mock HTTP
  transport, the CLI paths (including `not_configured`, which exits 2 without
  creating a session) and the small local llama.cpp runs above; no hosted
  endpoint or Ollama/vLLM server was called. The runner forwards the goal and
  the observation text (compact
  `text` lines by default; `WEBLENS_LLM_PROMPT_FORMAT=json` for the JSON
  observation) to whatever OpenAI-compatible
  `WEBLENS_LLM_BASE_URL`/`WEBLENS_LLM_MODEL` you configure, so a local
  Ollama/vLLM/LM Studio server works without any cloud key. The returned
  `answer` depends on the model following the `{"done": true, "answer":
  "..."}` contract; a weak model may finish with an empty answer or no answer
  field, and the answer is model output that should be checked against page
  evidence.
- **Engine backends are not equally validated.** `WEBLENS_BROWSER_BACKEND`
  selects `chromium` (default; the live hostile-fixture suite exercises this),
  `devtools` (WebLens' own engine: launches a local Chrome/Chromium/Edge with a
  throwaway profile behind the pinned egress proxy and speaks the DevTools
  Protocol over a stdlib WebSocket with no Playwright or Node; covered by
  transport/policy unit tests plus live loopback tests that skip when no
  browser binary is installed), `cdp` (attaches through Playwright to an
  operator-started loopback Chrome debugging port; the endpoint guard is unit
  tested, the live attach is not part of the offline suite) and `native`
  (static HTTP + lxml, no JavaScript, honestly warns `static_shell` on
  script-only pages). WebLens does not contain a from-scratch JavaScript engine
  or layout engine and does not ship a CDP, WebDriver or BiDi server; page
  scripts run only inside the browser binary. No engine solves or bypasses a
  challenge page. The per-engine benchmark
  (`benchmarks/results/2026-12-27_engine_benchmark.*`) is one loopback origin
  on one shared machine at 10 runs per arm; indicative only, and its devtools
  `large` scenario had one 6.8 s outlier out of 10 runs.
- **`browser_evaluate` is opt-in and narrow.** Off unless
  `WEBLENS_BROWSER_EVALUATE_ENABLED=true`; always requires the same one-use
  approval as a click; the expression is capped at 4,000 characters and the
  result returned as bounded JSON; refused (`unsupported`) on `native`. It is
  not needed for the document getter tools, which parse the current HTML with
  lxml.
- **Bandit on Python 3.14** hung at import inside the local project venv
  (observed twice, even with a writable `LOCALAPPDATA`); the identical
  `bandit -r src/weblens -ll -q` run via `py -3.13 -m bandit` (Bandit 1.9.4) in
  the clean Python 3.13 environment completes in seconds with exit 0. This is a
  local interpreter/tooling quirk; CI runs Bandit on a normal environment.
