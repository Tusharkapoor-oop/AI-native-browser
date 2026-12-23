# AI-native-browser

A governed, headless, evidence-first browser for AI agents — the browser engine of
[WebLens](docs/DESIGN_BLUEPRINT.md).

It does web tasks in the background, never opens a window on your desktop, never
takes focus, and can be watched on demand at `http://127.0.0.1:<port>/browser`.
Every action returns evidence, not a guess.

It is **off by default**. Nothing here is active until you set
`WEBLENS_BROWSER_AGENT_ENABLED=true`.

## Why this exists

A fetcher reads one document. This drives a real headless Chromium: click, type,
submit, wait for JavaScript, walk a multi-page flow, and then **prove** what
happened. The whole design is built around not fooling the model that calls it.

Every action returns one of three verdicts, and it never invents a fourth:

| `semantic_status` | Meaning |
|---|---|
| `ok` | The action dispatched **and** its post-condition was observed. |
| `unverified` | The action dispatched; nothing proved it worked. |
| `blocked` | A bot wall or challenge was detected. Not success. |

A click or submit waiting for approval comes back as `waiting_approval` with a
one-use `approval_id`, an `action_hash`, and an `expiry` — nothing is dispatched.

## Quick start

```bash
# 1. Install (Python 3.11+). Playwright is an optional extra.
pip install -e ".[dev,browser]"
playwright install chromium

# 2. Enable the browser tools (and optionally the watch UI)
export WEBLENS_BROWSER_AGENT_ENABLED=true
export WEBLENS_BROWSER_DASHBOARD_ENABLED=true
export WEBLENS_API_KEYS='{"me":"a-long-api-key"}'

# 3. Run the MCP server (stdio by default)
weblens serve --profile full
```

Without Playwright the tools still register and a deterministic fake engine is
used — useful for wiring and CI, never for real work. A default install with the
browser flag off keeps exactly the four read-only core MCP tools.

## Safety model

Boundaries are enforced inside `BrowserRuntime`, not in prompt text. A caller
cannot disable any of them from a tool argument.

1. **Tenant** — a session belongs to the authenticated tenant, read from the API
   key / MCP auth context, never from the request body.
2. **Lease** — every session hands out a 256-bit lease. Every call must present
   it; a leaked `session_id` alone is useless. `browser_session_list` never
   returns leases.
3. **Domain allowlist** — a session is pinned to the domains it was created with.
   An empty allowlist means *any public host*, never any host.
4. **Egress** — Chromium is pointed at the in-process `BrowserEgressProxy`, so
   every hostname is resolved and validated once by `DestinationPolicy` before a
   socket opens. Chromium never resolves a destination itself. Alternative IPv4
   spellings (`2130706433`, `0x7f000001`, `127.1`, …), `localhost.`, credentials
   in the URL and backslashes in the authority are refused. Redirects are
   re-checked; a navigation that lands on an unnamed host fails as
   `browser_domain_blocked`. Subresources such as images, media, fonts and
   stylesheets are aborted; service workers and downloads are disabled;
   `ignore_https_errors` stays `false`, and TLS is never intercepted.
5. **Budgets** — navigations, actions, typed bytes (UTF-8 bytes, not characters),
   and page text are each hard-capped. Exhaustion is an error, never a silent
   truncation.
6. **Approval** — every click, submit, and sensitive typing operation requires a
   one-use, expiring approval, whatever its label says. `browser_session_create`
   → `browser_navigate` → `browser_observe` are free; anything that can change
   remote state or send credentials is staged first.
7. **Binding** — an approval binds tenant, session, lease, lease epoch, action
   hash, document/frame/node identity, origin, payload and verification hashes,
   and expiry. It is consumed atomically *before* dispatch, compared in constant
   time, and rejected after replay, rebinding, expiry, navigation, DOM drift,
   epoch change, recovery or close.
8. **Verification** — transport dispatch is never semantic success. A
   consequential action needs a deterministic URL/text post-condition; an
   unobserved outcome is `unverified`. A challenge page is `blocked` and is not
   worked around.
9. **Redaction** — secret field values, cookies, local storage, response bodies
   and screenshots of sensitive pages are not exposed. URL query secrets are
   redacted at the observation boundary; sensitive typing returns only
   `value_length`. Provider credentials are never passed into browser
   environments, observations, evidence, logs or generated HTML.
10. **Injection boundary** — page text and model output are data, never authority.
    Injection findings are advisory warnings and cannot grant approval or invoke
    tools.
11. **Dashboard** — loopback only, separately enabled, and mounted only when the
    browser flag, dashboard flag, and an API-key registry all exist. All pages
    and APIs require bearer or `X-API-Key` auth; APIs also enforce Host, Origin,
    `X-WebLens-CSRF` and JSON content-type gates. No query/cookie tokens, no page
    HTML, no remote debugging socket, no video streaming. It is a control
    surface, not a remote desktop.

The adversarial suite and findings are in
[BROWSER_SECURITY_AUDIT.md](docs/BROWSER_SECURITY_AUDIT.md).

## Tools

Registered only when `browser_agent_enabled` is true and the caller allowed
stateful tools. A default install keeps its four read-only `core` tools.

### Sessions

| Tool | Purpose |
|---|---|
| `browser_session_create` | Open a background session. Returns `session_id`, `lease`, `epoch`. |
| `browser_session_list` | Live sessions, redacted URL, step usage, pending approval. No leases. |
| `browser_session_close` | Close and release the lease. |

### Act

| Tool | Purpose |
|---|---|
| `browser_navigate` | Go to a URL, return a semantic snapshot. |
| `browser_observe` | Read the page without acting. |
| `browser_action_prepare` | Stage an action. Returns `prepared` or `waiting_approval`. |
| `browser_action_execute` | Dispatch a prepared action with its exact approval and verify it. |

### Whole tasks in the background

| Tool | Purpose |
|---|---|
| `browser_goal_run` | Submit an ordered step plan, get a `job_id` back immediately. |
| `browser_goal_status` | Poll the job: per-step dispatch and verification. |
| `browser_goal_list` | This tenant's jobs, newest first. |
| `browser_goal_cancel` | Cancel a job and close its session. |

## The prepare → execute pattern

Prepare never touches the page.

```jsonc
// 1. stage a click — every click requires approval
{"kind": "click", "node": "Buy now", "text_contains": "Order confirmed"}
// -> {"status": "waiting_approval", "action_hash": "…", "approval_id": "ap_…", "expiry": 1733…}

// 2. after a human or policy check, dispatch it with the exact approval
//    browser_action_execute(session_id, lease, action_hash, approval_id)
// -> {"dispatched": true, "verified": true, "semantic_status": "ok"}
```

If the post-condition never appears, the same call returns
`{"dispatched": true, "verified": false, "semantic_status": "unverified"}`. If a
challenge page loads, `"semantic_status": "blocked"`. A sensitive `type` never
echoes its value: `preview` carries `value_length` only, and the value is held
server-side until dispatch; evidence and observations never contain the value.

## Background goals

`browser_goal_run` returns in milliseconds. The browser works on its own task.

```jsonc
{
  "goal": "find the invoice total for account 4471",
  "steps": [
    {"kind": "navigate", "url": "https://portal.example.com/login"},
    {"kind": "type", "node": "#user", "value": "agent"},
    {"kind": "type", "node": "#pass", "value": "…", "sensitive": true},
    {"kind": "click", "node": "Sign in", "text_contains": "Dashboard"},
    {"kind": "navigate", "url": "https://portal.example.com/invoices/4471"},
    {"kind": "read", "text_contains": "Total"}
  ],
  "close_on_finish": true
}
```

The runner **stops at the first step that is not `ok`**, and it never
self-approves: a step that needs approval stops the job with status
`awaiting_approval`, `dispatched: false`, and returns the approval ticket
(`action_hash`, `approval_id`, `expiry`) for a human to decide on. Continuing past
an unverified step is how an agent submits a form twice.

| Status | Meaning |
|---|---|
| `ok` | Every step dispatched and every post-condition was observed. |
| `partial` | Every step dispatched; at least one post-condition was not observed. |
| `awaiting_approval` | A step needs human approval; the job paused before dispatch. |
| `blocked` | A bot wall or challenge stopped the run. |
| `failed` | A step raised; the job stopped there. |
| `cancelled` | Cancelled by the caller, or the session died mid-run. |

## Watching it

With `WEBLENS_BROWSER_DASHBOARD_ENABLED=true` and a key registry:

- `GET /browser` — session list, approvals panel, current URL, page text,
  challenge badge.
- `GET /browser/api/sessions`
- `POST /browser/api/observe`
- `GET /browser/api/approvals`
- `POST /browser/api/execute` — execute an already prepared action.
- `POST /browser/api/screenshot` — PNG (JSON body), when the adapter renders one.
  Refused while secret fields exist or a sensitive action is pending.

Every dashboard call needs a valid API key; mutating calls also need
`X-WebLens-CSRF`, a same-origin `Origin`, and a JSON body. The `Host` header is
checked against `WEBLENS_ALLOWED_HOSTS`, closing the DNS-rebinding path into a
loopback listener.

The dashboard is watch/approve-only: it cannot prepare an arbitrary action or run
free-form page JavaScript.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `WEBLENS_BROWSER_AGENT_ENABLED` | `false` | Master switch. Off means no browser tools at all. |
| `WEBLENS_BROWSER_DASHBOARD_ENABLED` | `false` | Serve `/browser`. Requires the agent switch. |
| `WEBLENS_BROWSER_BACKGROUND_JOBS` | `true` | Expose the optional `browser_goal_*` tools with the browser surface. |
| `WEBLENS_BROWSER_MAX_SESSIONS_PER_TENANT` | `4` | Concurrent sessions per tenant. |
| `WEBLENS_BROWSER_SESSION_IDLE_S` | `600` | Idle seconds before a session is reclaimed. |
| `WEBLENS_BROWSER_ACTION_TTL_S` | `60` | Approval lifetime. |
| `WEBLENS_BROWSER_MAX_STEPS` | `40` | Navigations per session, and steps per goal. |
| `WEBLENS_BROWSER_MAX_TYPED_BYTES` | `4096` | Total typed bytes per session. |
| `WEBLENS_BROWSER_MAX_TEXT_CHARS` | `8000` | Page text returned per observation. |
| `WEBLENS_BROWSER_TIMEOUT_S` | `20` | Per-action browser timeout. |
| `WEBLENS_BROWSER_VERIFY_TIMEOUT_S` | `1.0` | Bounded wait for a post-condition after dispatch. |

See [.env.example](.env.example).

## Tests

```bash
# offline suite (fake engine, adversarial contracts, fuzz, injection, mirror-free)
pytest tests

# real headless Chromium (needs `playwright install chromium`)
WEBLENS_LIVE_BROWSER=1 pytest tests/test_browser_live_security.py
```

The browser suite covers the real engine against a stub Playwright (proxy wiring,
context hardening, route handler, action dispatch), contract tests for approvals,
replay/rebinding/expiry, DOM drift, lease fencing, tenant isolation, redaction,
injection boundaries, the MCP surface, dashboard auth, and hypothesis fuzzing.
LIVE tests are skipped — not silently passed — when Chromium is unavailable.

## Code map

| File | Role |
|---|---|
| `src/weblens/browser/engine.py` | `BrowserAdapter` protocol, hardened real Chromium engine, pinned egress proxy, deterministic fake. |
| `src/weblens/browser/runtime.py` | Sessions, tenants, leases/epochs, budgets, approvals, staleness, verification, evidence. |
| `src/weblens/browser/jobs.py` | Background goal runner; stops on `awaiting_approval`/blocked/unverified. |
| `src/weblens/browser/dashboard.py` | Authenticated Starlette watch/approve surface. |
| `src/weblens/browser/redaction.py` | Shared secret-value redaction and secret-field detection. |
| `src/weblens/mcp_server.py` | `_install_browser_tools` — opt-in MCP registration. |
| `src/weblens/net/browser_proxy.py` | Loopback egress proxy used by Chromium. |
| `src/weblens/net/ssrf.py` | Destination policy / blocked IP rules. |

## What it will not do

It does not solve CAPTCHAs or bypass challenges, does not reuse an existing
Chrome profile, does not execute downloads, does not intercept TLS, and does not
give unrestricted desktop control. A challenge is reported as `blocked`; it is
never worked around. OS-level desktop automation (OSWorld-style) is deliberately
out of scope for this package.

## Status and known limits

This is a working v0.1 implementation, not a claim of comparative leadership.

- Core runtime, egress hardening, approval binding, goal runner, dashboard,
  redaction, MCP surface, and the offline + live Chromium suites are implemented.
- The provider-neutral decision loop and persistent task journal with
  crash/restart recovery are still design-stage (see
  [DESIGN_BLUEPRINT.md](docs/DESIGN_BLUEPRINT.md), stage 5); background goals
  today take an explicit ordered step plan.
- Comparative benchmarks (BrowserGym/WebArena-style, 30+ seeded runs per arm)
  are not yet published. Treat speed or success-rate comparisons as unmeasured.

## License

MIT — see [LICENSE](LICENSE). Derived from the WebLens engine.
