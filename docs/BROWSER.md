# Browser (opt-in, headless)

A standalone browser for agents: it does web tasks in the background, never
opens a window on your desktop, never takes focus, and can be watched on demand
at `http://127.0.0.1:<port>/browser`.

It is **off by default**. Nothing in this document is active until you set
`WEBLENS_BROWSER_AGENT_ENABLED=true`.

## What it does that a plain fetch cannot

A fetcher reads one document. This drives a real browser: click, type, submit,
wait for JavaScript, walk a multi-page flow, and then **prove** what happened.
Every action returns one of three verdicts, and it never invents a fourth:

| `semantic_status` | Meaning |
|---|---|
| `ok` | The action dispatched **and** its post-condition was observed. |
| `unverified` | The action dispatched; nothing proved it worked. |
| `blocked` | A bot wall or challenge was detected. Not success. |

There is no "success" without evidence. That is the whole design.

## Enable it

```bash
# minimum: browsing tools on, no dashboard
export WEBLENS_BROWSER_AGENT_ENABLED=true

# plus the watch UI
export WEBLENS_BROWSER_DASHBOARD_ENABLED=true
export WEBLENS_API_KEYS='{"me":"a-long-api-key"}'

weblens serve --http --profile full
```

Playwright is an optional extra:

```bash
pip install 'weblens[browser]'
playwright install chromium
```

Without it, the browser tools still register and the `FakeBrowserEngine` path is
used — useful for wiring and for CI, never for real work.

## Safety model

Six boundaries, all enforced inside `BrowserRuntime`. A caller cannot disable
any of them from a tool argument.

1. **Tenant** — a session belongs to the authenticated tenant. The tenant is
   read from the API key, never from the request body.
2. **Lease** — every session hands out a 256-bit lease. Every call must present
   it. A leaked `session_id` alone is useless.
3. **Domain allowlist** — a session is pinned to the domains it was created
   with. `docs.example.com` matches `example.com`; `notexample.com` does not.
   An empty allowlist means *any public host*, never any host: the egress policy
   below still applies.
4. **Budgets** — navigations, actions, typed bytes and page text are each
   capped. Typed bytes are measured in UTF-8 bytes, not characters, so multi-byte
   text cannot overflow a 4-byte-per-character budget. Exhaustion is a hard
   error, never a silent truncation.
5. **Approval** — a sensitive or consequential action is *prepared*, hashed and
   held. It only runs when the exact `approval_id` is presented, and that
   approval expires (`WEBLENS_BROWSER_ACTION_TTL_S`, default 60s). A snapshot ref
   such as `e3` is resolved against the live document before classification, so
   a ref cannot smuggle a "Buy now" click past the mutation gate.
6. **Freshness** — a prepared action is bound to the document generation it was
   prepared against. Navigating away turns it into a `browser_stale_element`
   error rather than a click on the wrong page.

Egress is the same boundary the rest of the engine uses: Chromium is pointed at
the in-process `BrowserEgressProxy`, so every hostname is resolved and validated
once by `DestinationPolicy` before a socket opens. Chromium never resolves a
destination itself, which closes the DNS-rebinding gap. Alternative IPv4
spellings that the WHATWG parser accepts (`2130706433`, `0x7f000001`,
`017700000001`, `127.1`) are normalised to dotted-quad before the IP rules run,
so a browser-accepted form cannot slip past a Python-only check. `localhost.`,
credentials in the URL, and backslashes in the authority are refused. A
navigation that *lands* on a host the caller never named — a redirect, or an
adapter that reports a different document — is re-checked in the runtime and
fails as `browser_domain_blocked` without consuming the step budget. Images,
media, fonts and stylesheets are aborted; downloads are disabled;
`ignore_https_errors` stays `false`.

The full adversarial suite and its findings are in
[BROWSER_SECURITY_AUDIT.md](BROWSER_SECURITY_AUDIT.md).

## Tools

Registered only when `browser_agent_enabled` is true. A default install keeps
exactly its four read-only `core` tools.

### Sessions

| Tool | Purpose |
|---|---|
| `browser_session_create` | Open a background session. Returns `session_id`, `lease`, `epoch`. |
| `browser_session_list` | Live sessions, current URL, step usage, pending approval. |
| `browser_session_close` | Close and release the lease. |

### Act

| Tool | Purpose |
|---|---|
| `browser_navigate` | Go to a URL, return a semantic snapshot. |
| `browser_observe` | Read the page without acting. |
| `browser_action_prepare` | Stage an action. Returns `prepared` or `waiting_approval`. |
| `browser_action_execute` | Dispatch a prepared action and verify it. |

### Whole tasks in the background

| Tool | Purpose |
|---|---|
| `browser_goal_run` | Submit an ordered step plan, get a `job_id` back immediately. |
| `browser_goal_status` | Poll the job: per-step dispatch and verification. |
| `browser_goal_list` | This tenant's jobs, newest first. |
| `browser_goal_cancel` | Cancel a job and close its session. |

## The prepare → execute pattern

This is the core loop. Prepare never touches the page.

```jsonc
// 1. stage a click on "Buy now" — the word makes it consequential
{"kind": "click", "node": "Buy now", "text_contains": "Order confirmed"}
// -> {"status": "waiting_approval", "action_hash": "…", "approval_id": "ap_…", "expiry": 1733…}

// 2. after a human or policy check, dispatch it with the exact approval
//    browser_action_execute(session_id, lease, action_hash, approval_id)
// -> {"dispatched": true, "verified": true, "semantic_status": "ok"}
```

If the post-condition does not appear, the same call returns
`{"dispatched": true, "verified": false, "semantic_status": "unverified"}`. If a
challenge page loads, `"semantic_status": "blocked"`.

A sensitive `type` never echoes its value: `preview` carries `value_length`
only, and the value is held server-side until dispatch.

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

The runner **stops at the first step that is not `ok`**. Continuing past an
unverified step is how an agent submits a form twice. Final status is one of:

| Status | Meaning |
|---|---|
| `ok` | Every step dispatched and every post-condition was observed. |
| `partial` | Every step dispatched; at least one post-condition was not observed. |
| `blocked` | A bot wall stopped the run. |
| `failed` | A step raised; the job stopped there. |
| `cancelled` | Cancelled by the caller, or the session died mid-run. |

Mark a step `"description": "optional: …"` to let the run continue past its
verification miss.

## Watching it

With `WEBLENS_BROWSER_DASHBOARD_ENABLED=true`:

- `GET /browser` — a live view: session list, current URL, page text, challenge
  badge. Polls every few seconds.
- `GET /browser/api/sessions`
- `POST /browser/api/observe`
- `POST /browser/api/execute`
- `GET /browser/api/screenshot/{session_id}?lease=…` — PNG, when the adapter
  renders one.

Every mutating dashboard call needs three things: a valid API key, a
`X-WebLens-CSRF` header, and a same-origin `Origin`. The `Host` header is
checked against `WEBLENS_ALLOWED_HOSTS`, which closes the DNS-rebinding path into
a loopback listener.

The dashboard is watch-only. It cannot prepare an action; approval still has to
come through the MCP surface.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `WEBLENS_BROWSER_AGENT_ENABLED` | `false` | Master switch. Off means no browser tools at all. |
| `WEBLENS_BROWSER_DASHBOARD_ENABLED` | `false` | Serve `/browser`. Requires the agent switch. |
| `WEBLENS_BROWSER_MAX_SESSIONS_PER_TENANT` | `4` | Concurrent sessions per tenant. |
| `WEBLENS_BROWSER_SESSION_IDLE_S` | `600` | Idle seconds before a session is reclaimed. |
| `WEBLENS_BROWSER_ACTION_TTL_S` | `60` | Approval lifetime. |
| `WEBLENS_BROWSER_MAX_STEPS` | `40` | Navigations per session, and steps per goal. |
| `WEBLENS_BROWSER_MAX_TYPED_BYTES` | `4096` | Total typed bytes per session. |
| `WEBLENS_BROWSER_MAX_TEXT_CHARS` | `8000` | Page text returned per observation. |
| `WEBLENS_BROWSER_TIMEOUT_S` | `20` | Per-action browser timeout. |

## What it will not do

It does not solve CAPTCHAs, does not reuse an existing Chrome profile, does not
execute downloads, and does not give unrestricted desktop control. A challenge
is reported as `blocked`; it is never worked around.

## Code map

| File | Role |
|---|---|
| `browser/engine.py` | `BrowserAdapter` protocol, real Chromium engine, deterministic fake. |
| `browser/runtime.py` | Sessions, leases, policy, budgets, approvals, verification. |
| `browser/jobs.py` | Background goal runner. |
| `browser/dashboard.py` | Starlette watch surface. |
| `mcp_server.py` | `_install_browser_tools` — opt-in registration. |

## Tests

```bash
pytest weblens/tests/test_browser_engine.py \
       weblens/tests/test_browser_runtime.py \
       weblens/tests/test_browser_jobs.py \
       weblens/tests/test_browser_dashboard.py \
       weblens/tests/test_browser_mcp.py
```

`test_browser_engine.py` runs the real engine against a stub Playwright, so the
proxy wiring, context hardening, route handler and action dispatch are all
covered without a browser binary. `test_browser_optional.py` is the live
Chromium test and skips when the extra is absent.
