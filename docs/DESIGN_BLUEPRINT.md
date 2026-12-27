# WebLens interactive browser construction blueprint

Status: design reviewed; Stages 1-5 implemented and verified (offline suite plus live Chromium hostile tests), including the independent Stage-5 adversarial suite. Stage 6 local documentation and seeded local benchmark (30 runs per scenario per arm, `benchmarks/browser_benchmark.py`) are done; BrowserGym/WebArena evaluation has not been run. Four engine backends now ship behind the same governed runtime (`chromium`, `devtools`, `native`, `cdp`), with a per-engine local benchmark (`benchmarks/engine_benchmark.py`, results in `benchmarks/results/2026-12-27_engine_benchmark.*`). This plan does not claim comparative leadership.

## Objective and boundaries

Deliver one WebLens engine with two interfaces: the existing MCP tools and an explicitly enabled standalone, headless browser controlled through MCP and an on-demand local dashboard. Preserve existing read-only extraction and renderer behavior. Success means independently observed task post-conditions, safe recovery and useful evidence, not a feature count.

Do not bypass CAPTCHA/challenges, execute downloads, use an existing Chrome profile, provide unrestricted desktop control, or weaken normal certificate validation. Provider credentials stay outside browser storage, observations, evidence, logs and generated HTML. No credentials belong in the repository.

## Architecture and trust boundaries

Source lives in `src/weblens`; this standalone export has no mirror copy. Preserve unrelated files when porting changes back.

1. `browser/engine.py` owns the `BrowserAdapter` protocol and the hardened headless Chromium engine (`chromium`) plus a `BrowserEgressProxy`. Every browser context is new and isolated; service workers and downloads are blocked. All HTTP(S) requests pass hostname/port checks at interception and DNS-pinned checks at proxy connection time. Redirects receive the same treatment. Do not route browser traffic through an external proxy that bypasses the pinned egress proxy. `WEBLENS_BROWSER_BACKEND` selects one of four adapters, each behind the same governed runtime (leases, allowlist, `DestinationPolicy`, approvals, challenge stops, budgets) and each declaring `capabilities()`: `chromium` (Playwright launch, what the hostile-fixture suite exercises), `devtools` (`browser/devtools_engine.py` — WebLens' own live engine that launches a local Chrome/Chromium/Edge with a throwaway profile behind the pinned egress proxy and speaks the DevTools Protocol over a stdlib WebSocket in `browser/devtools.py`; no Playwright or Node), `cdp` (`browser/cdp.py` — attaches to an operator-started loopback Chrome debugging port through Playwright, refusing non-loopback/credential/port-less endpoints), and `native` (`browser/native.py` — static `httpx` fetch checked hop-by-hop by `DestinationPolicy` plus lxml extraction, no JavaScript, honestly warns `static_shell` on script-only pages). `browser/pagemeta.py` shares lxml document parsing across engines so document getter tools return the same shape. WebLens does not implement a JavaScript engine or layout engine and does not ship a CDP/WebDriver/BiDi server; page scripts run only in the browser binary.
2. `browser/runtime.py` owns per-tenant sessions and a single asyncio lock per live session. Session ids are unguessable; an opaque lease and monotonically increasing epoch fence ownership. One owner may act in a session; parallel research may use different sessions. Idle expiry, explicit close and recovery invalidate pending actions.
3. Observations are bounded JSON: document/frame identity, origin, redacted URL/title/text, stable-for-document node handles and action affordances. Secret field values, cookies, local storage, response bodies and screenshots of sensitive pages are not exposed. Injection findings are warnings only, never authorization.
4. Preparation stores a canonical action descriptor. A model/provider can propose only typed JSON; deterministic policy validates kind, target, origin, value size, verification predicate and sensitivity. Page text and model text cannot invoke tools or grant approval.
5. Every click, submit and sensitive typing operation requires a one-use, expiring approval. Approval binds tenant, session, lease, lease epoch, action hash, document/frame/node identity, origin, payload/verification hashes and expiry. The expected hash is compared in constant time. Navigation, DOM mutation, document changes, recovery, close and epoch changes invalidate it.
6. Under the session lock, validate then atomically mark approval consumed before dispatching the stored descriptor. Never reconstruct execution from model output. No automatic reissue or retry follows a dispatch error. Record `dispatched`, `verified` and `semantic_status` separately. Consequential actions require a deterministic URL/text post-condition; unobserved outcomes are `unverified`, never success. Challenges are `blocked`.
7. The provider-neutral decision protocol accepts observations and budget state and returns a proposal. It cannot access browser cookies, credentials or runtime dispatch. Provider adapters are a later stage; local-model support follows the same protocol.
8. The dashboard is loopback-only and separately enabled. All dashboard pages and APIs require bearer or X-API-Key authentication. APIs also enforce exact Host/Origin validation, JSON bodies and a CSRF header. No query/cookie tokens, page HTML, secrets, remote debugging socket or video streaming. The dashboard is a control surface, not a remote desktop.

## Review findings resolved

- Approval races: one per-session lock; consume before dispatch; atomic in-memory lifecycle.
- Egress escapes: pinned loopback proxy, route checks, no external-proxy override, normal TLS validation. The review suggestion to intercept browser TLS is rejected.
- Dashboard authentication: explicit registry auth and Host/Origin/CSRF/JSON gates; loopback is not sufficient.
- Secret leakage: sensitive values never returned; typed fields read back empty; redact URL query secrets and bound all text/evidence.
- False verification: transport dispatch is not semantic success; explicit post-conditions and blocked states are mandatory.
- Stale elements: handles contain document, epoch and generation; navigation/DOM changes reject them.
- Lease fencing/double submission: tenant-bound lease plus epoch; only current owner can dispatch once.
- Typing/budget abuse: per-session step and typed-byte limits, bounded values/text, target restrictions and sensitive-input approval.

## Delivery stages and acceptance

### 1. Opt-in configuration and foundation (implemented)

Add `browser_agent_enabled=False`, bounded sessions/steps/typed bytes/idle/action TTL, and `browser_dashboard_enabled=False`. Compose the runtime lazily in `WebLens`, preserve default startup and close it during service shutdown. Implement session ownership, navigation, observation, prepare and approve/execute with injectable browser adapter for deterministic tests.

Exit: disabled browser has no effect; fake-adapter tests cover tenant isolation, ownership, navigation invalidation, exact hashes, replay/rebinding/expiry, dispatch failure, blocked and verified/unverified outcomes.

### 2. Core browser MCP surface (implemented; six original operations, extended to 30 browser tools at the full profile)

When browser agent and stateful tools are enabled expose `browser_session_create`, `browser_session_list`, `browser_navigate`, `browser_observe`, `browser_action_prepare`, `browser_action_execute`. Those six operations were the initial surface; the shipped full profile adds lifecycle, one-call action/find/wait/extract helpers, handoff, background goals, the one-call `browser_agent_run`, read-only document getter tools (`browser_html`, `browser_links`, `browser_markdown`, `browser_metadata`, `browser_tables`, `browser_forms`, `browser_tree`, `browser_structured_data`, `browser_cookies`), rendering tools (`browser_screenshot`, `browser_pdf`) and opt-in approval-gated `browser_evaluate` (30 `browser_*` tools, 44 tools total at the full profile with stateful and background-job tools enabled; verified with `build_server(...).list_tools()` at this revision). Existing core profile without opt-in remains exactly four read-only tools. Mutating annotations are accurate; tenant comes only from authenticated context. Return `waiting_approval`, `unverified`, `blocked` or `ok` explicitly.

Exit: schema/call tests, authentication tests and all pre-existing MCP tests pass.

### 3. Authenticated dashboard (implemented)

Register `/browser` and `/browser/api/*` only when both browser flags are on and a registry exists. UI displays sessions and approvals and can observe or execute an already prepared action. No direct free-form page JavaScript or automatic replay.

Exit: hostile Host/Origin/auth/CSRF/content-type tests and disabled-route tests pass.

### 4. Real Chromium integration and hostile fixtures (implemented)

Playwright 1.65.3 and Chromium were installed in the isolated project environment. `tests/test_browser_hostile_live.py` drives a local fixture server in real Chromium and covers delayed verification, navigation invalidation, DOM drift, challenge `blocked`, injection labelling, secret field redaction with screenshot refusal, download rejection, blocked subresources and expired approvals; all live tests pass with `WEBLENS_LIVE_BROWSER=1`.

Install only the existing `browser` optional dependency into the isolated project `.venv`, with explicit user confirmation before installation. Test a local fixture server with forms, delayed effects, navigation, DOM drift, challenge page, injection text, secret fields, blocked downloads and forbidden subresources. Do not mark missing Chromium as proof of behavior.

Exit: observed real-browser tests prove proxy use, node invalidation and semantic verification. Record logs and hashes before calling it verified.

### 4b. WebLens-owned engine backends and engine benchmark (implemented)

`devtools` is WebLens' own live engine: a stdlib WebSocket DevTools client plus launcher (`browser/devtools.py`) and a `DevToolsEngine` (`browser/devtools_engine.py`) that routes every request through CDP `Fetch` interception with the same session allowlist, `DestinationPolicy`, adblock filter and challenge detection as the Chromium engine, applies the same observation/snapshot generation rules and approval-gated actions, and adds screenshot/PDF/cookies/evaluate capabilities only when connected. A missing browser binary surfaces as the readiness issue `browser_executable_not_found` (with `WEBLENS_BROWSER_EXECUTABLE` override and Playwright/system-browser auto-discovery). `browser_evaluate`, `browser_act(kind='evaluate')` and `weblens page --eval` are off by default (`WEBLENS_BROWSER_EVALUATE_ENABLED`), always approval-gated, bounded to 4,000 characters and unavailable on `native`. `tests/test_browser_devtools_transport.py` covers the stdlib WebSocket/CDP transport, `tests/test_browser_devtools_engine.py` covers request policy, adblock metrics, popup closing, snapshot/generation rules and live loops against a loopback fixture (live cases skip when no browser binary is installed), and `tests/test_browser_native.py` covers the static engine, backend selection and the loopback CDP guard. `benchmarks/engine_benchmark.py` drives the same governed runtime against one loopback fixture origin: at 10 runs per scenario per engine on Windows 11 / CPython 3.14.0 / Playwright 1.65.3, warm static-navigate p50 was native 17.3 ms (no JS, 7 text chars), devtools 380.2 ms and chromium 879.4 ms (both executing JS, 95 chars on the `js_app` fixture); cold first navigate was native 945.3 ms, devtools 424.8 ms, chromium 1507.9 ms. These are single-machine indicative numbers, not a conformance score; the devtools `large` scenario had one 6.8 s outlier out of 10 runs.

### 5. Persistence, recovery and provider loop (implemented)

`browser/journal.py` writes a bounded, secret-free JSONL metadata journal when `browser_journal_enabled` is set: effects are recorded as intent before dispatch and given a terminal outcome after; jobs are recorded without goal text. Restart marks unfinished effects/jobs `uncertain`, fences all prior leases and approvals, and never replays. `browser/decision.py` provides the provider-neutral `DecisionProvider` protocol and bounded `run_decision_loop`; it stops with `awaiting_approval` without self-approval, returns `needs_review` while uncertain recovery exists unless explicitly acknowledged, and pauses for handoff. Contracts are covered by `tests/test_browser_recovery.py` and `tests/test_browser_decision.py`.

Exit: crash/restart tests show approvals unusable and uncertain effects paused for a new semantic decision.

### 6. Evaluation and documentation (local scope complete; BrowserGym/WebArena deferred)

Benchmark deterministic local tasks first: fixture forms/search/read tasks, at least 30 seeded runs per arm before comparative claims; report verified completion, false-success rate, recovery correctness, p50/p95 latency, steps and tokens. Then run BrowserGym/WebArena-style evaluation with explicit versions, seeds and environment. OSWorld requires a separate VM-sandbox milestone. Update API/security/known-limit documentation only to the implemented level. Rollback by disabling both browser flags; no existing extraction migration is required.

## Cold-start execution contract

A fresh agent must read this plan, `docs/BROWSER.md`, `docs/BROWSER_SECURITY_AUDIT.md`, existing renderer/egress/tenancy code and relevant tests. Work only in `src/weblens` and the assigned new test files; preserve unrelated modifications, assign exclusive new test files to a Logfare tester, run focused and full tests, and clean only artifacts created by this browser work. Do not commit, push or deploy without explicit authorization.

Status: the isolated project environment contains Playwright 1.65.3 and Chromium; offline and live Chromium suites pass with `WEBLENS_LIVE_BROWSER=1`. The seeded local benchmark is run (`benchmarks/browser_benchmark.py`, 30 runs per scenario per arm, arms interleaved by seed, results in `benchmarks/results/browser_benchmark.{json,md}`; Python 3.14.0, Windows-11-10.0.26300-SP0, Playwright 1.65.3): both arms completed read/form/search at 100% with 0% false success (no false success is injected by the fixtures). Governance added latency and, in the drift fixture where the pay button is replaced after prepare, refused the stale action; the naive script clicked the replacement target in 100% of runs. After a simulated crash, a fresh governed runtime loaded the journal, surfaced the uncertain effect and did not replay it; the naive arm is a scripted full rerun and posted twice. The drift and recovery rows are mechanism checks by construction, not measured failure rates of an alternative framework. Remaining: BrowserGym/WebArena-style evaluation; no cross-system comparative performance or success-rate claims are made.
