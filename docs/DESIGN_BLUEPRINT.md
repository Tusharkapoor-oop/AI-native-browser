# WebLens interactive browser construction blueprint

Status: design reviewed; foundation implementation in progress. This plan does not claim a shipped browser or comparative leadership.

## Objective and boundaries

Deliver one WebLens engine with two interfaces: the existing MCP tools and an explicitly enabled standalone, headless browser controlled through MCP and an on-demand local dashboard. Preserve existing read-only extraction and renderer behavior. Success means independently observed task post-conditions, safe recovery and useful evidence, not a feature count.

Do not bypass CAPTCHA/challenges, execute downloads, use an existing Chrome profile, provide unrestricted desktop control, or weaken normal certificate validation. Provider credentials stay outside browser storage, observations, evidence, logs and generated HTML. No credentials belong in the repository.

## Architecture and trust boundaries

Canonical source is `weblens/src/weblens`; `src/weblens` is synchronized only with `tools/sync_mirror.py --write`. Preserve all unrelated working-tree changes.

1. `browser/engine.py` owns a hardened headless Chromium process and a `BrowserEgressProxy`. Every browser context is new and isolated; service workers and downloads are blocked. All HTTP(S) requests pass hostname/port checks at interception and DNS-pinned checks at proxy connection time. Redirects receive the same treatment. Do not route browser traffic through an external proxy that bypasses the pinned egress proxy.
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

### 1. Opt-in configuration and foundation (current)

Add `browser_agent_enabled=False`, bounded sessions/steps/typed bytes/idle/action TTL, and `browser_dashboard_enabled=False`. Compose the runtime lazily in `WebLens`, preserve default startup and close it during service shutdown. Implement session ownership, navigation, observation, prepare and approve/execute with injectable browser adapter for deterministic tests.

Exit: disabled browser has no effect; fake-adapter tests cover tenant isolation, ownership, navigation invalidation, exact hashes, replay/rebinding/expiry, dispatch failure, blocked and verified/unverified outcomes.

### 2. Six-operation MCP surface

When browser agent and stateful tools are enabled expose `browser_session_create`, `browser_session_list`, `browser_navigate`, `browser_observe`, `browser_action_prepare`, `browser_action_execute`. Existing core profile without opt-in remains exactly four read-only tools. Mutating annotations are accurate; tenant comes only from authenticated context. Return `waiting_approval`, `unverified`, `blocked` or `ok` explicitly.

Exit: schema/call tests, authentication tests and all pre-existing MCP tests pass.

### 3. Authenticated dashboard

Register `/browser` and `/browser/api/*` only when both browser flags are on and a registry exists. UI displays sessions and approvals and can observe or execute an already prepared action. No direct free-form page JavaScript or automatic replay.

Exit: hostile Host/Origin/auth/CSRF/content-type tests and disabled-route tests pass.

### 4. Real Chromium integration and hostile fixtures

Install only the existing `browser` optional dependency into the isolated project `.venv`, with explicit user confirmation before installation. Test a local fixture server with forms, delayed effects, navigation, DOM drift, challenge page, injection text, secret fields, blocked downloads and forbidden subresources. Do not mark missing Chromium as proof of behavior.

Exit: observed real-browser tests prove proxy use, node invalidation and semantic verification. Record logs and hashes before calling it verified.

### 5. Persistence, recovery and provider loop

Persist only non-secret resumable task metadata with bounded retention; never cookies, sensitive values or usable approvals. A restart/recovery fences prior leases and marks in-flight effects uncertain. Add provider adapter and bounded task loop after primitive operations pass. No autonomous submission replay.

Exit: crash/restart tests show approvals unusable and uncertain effects paused for a new semantic decision.

### 6. Evaluation and documentation

Benchmark deterministic local tasks first: fixture forms/search/read tasks, at least 30 seeded runs per arm before comparative claims; report verified completion, false-success rate, recovery correctness, p50/p95 latency, steps and tokens. Then run BrowserGym/WebArena-style evaluation with explicit versions, seeds and environment. OSWorld requires a separate VM-sandbox milestone. Update API/security/known-limit documentation only to the implemented level. Rollback by disabling both browser flags; no existing extraction migration is required.

## Cold-start execution contract

A fresh agent must read this plan, `docs/ARCHITECTURE.md`, `docs/FEATURE_ACCEPTANCE_CRITERIA.md`, existing renderer/egress/tenancy code and relevant tests. Work only in canonical source, preserve unrelated modifications, assign exclusive new test files to a Logfare tester, run focused and full tests, synchronize the mirror and verify it with `--check`. Clean only artifacts created by this browser work. Do not commit, push or deploy without explicit authorization.

Current blocker: `weblens/.venv` does not contain Playwright. Pure policy tests use a fake adapter; real-Chromium verification remains explicitly pending. The active system Python has Playwright but is not a substitute for the project's isolated environment.
