# AI-native-browser

A governed, headless, evidence-first browser for AI agents — the browser engine of
[WebLens](docs/DESIGN_BLUEPRINT.md).

It does web tasks in the background, never opens a window on your desktop, never
takes focus, and can be watched on demand at `http://127.0.0.1:<port>/browser`.
Every action returns evidence, not a guess.

It is **off by default**. Nothing here is active until you set
`WEBLENS_BROWSER_AGENT_ENABLED=true`, or start the explicit one-command desktop
mode with `weblens tray` (browser agent + dashboard + full MCP profile).

<p align="center">
  <img src="docs/assets/dashboard-session.png" alt="The WebLens dashboard: live AI activity feed, a pending approval, and the watched page with live text and a screenshot" width="900">
</p>

<p align="center"><em>The real <code>/browser</code> dashboard during one governed session - captured from the
running app against a local loopback fixture. More in <a href="#screenshots">Screenshots</a>,
<a href="#demo">Demo</a> and <a href="#how-it-works">How it works</a>.</em></p>

## Why this exists

A fetcher reads one document. This drives a real browser — Playwright-launched
headless Chromium by default, WebLens' own stdlib DevTools engine (`devtools`,
which launches a local Chrome/Chromium/Edge with no Playwright or Node), an
attached loopback Chrome debugging port (`cdp`), or WebLens' own static
HTTP+lxml reader (`native`, no JavaScript) — click, type, submit, wait for
JavaScript, walk a multi-page flow, and then **prove** what happened. The whole
design is built around not fooling the model that calls it.

Every dispatched action reports one of three `semantic_status` verdicts, and
only these three:

| `semantic_status` | Meaning |
|---|---|
| `ok` | The action dispatched **and** its post-condition was observed. |
| `unverified` | The action dispatched; nothing proved it worked. |
| `blocked` | A bot wall or challenge was detected. Not success. |

A click or submit waiting for approval comes back with the separate loop status
`waiting_approval` — a one-use `approval_id`, an `action_hash`, and an `expiry` —
and nothing is dispatched. `awaiting_human`, `needs_review` and `stalled` are
likewise control statuses, not a fourth action verdict.

## Screenshots

Every image below is a real capture of the running app in its default
configuration (headless Chromium backend, adblock on, dashboard behind the
API-key sign-in). The site shown is a **local loopback fixture** served on
`127.0.0.1` for the capture - a fictional company, not a live website.

![Dashboard: live AI activity](docs/assets/dashboard-activity.png)

**Live activity (`/browser`).** One open session, the pending-approvals panel,
the filter chips and the timeline: `session_open`, `navigate`, `markdown`,
`metadata`, `tables`, `extract` (3 records), `find`, `challenge` (vendor
`cloudflare`), `approval_requested` for `click #check-status`,
`action_executed -> ok (approved)`, and a second ticket still waiting. The right
panel stays empty until you pick a session to watch.

![Dashboard: watching a session](docs/assets/dashboard-session.png)

**Watching a session.** After selecting the session and entering its lease, the
right panel shows the watched URL, the live page text and a PNG returned by the
`screenshot` button. The pending `click · a[href="/"]` ticket in the sidebar is
real: it is staged, counting down, and not dispatched.

![The order page after the approved click](docs/assets/page-screenshot.png)

**What the browser saw.** The order page after the approved `click #check-status`
executed: the button filled in "Order A7-2041 shipped - arriving Tue, Dec 29" -
the exact post-condition the action was verified against, so `semantic_status: ok`
with evidence `verified=text_contains='Order A7-2041 shipped'=hit`.

## Demo

![Animated demo of the WebLens dashboard](docs/assets/demo.gif)

A 26-second cut of the `/browser` dashboard recorded during that run (5 fps,
800 px). In order: the live feed fills with reads, `extract`, `find` and the
`challenge` stop; a `click` becomes an approval ticket; the operator selects the
session (accepting the lease prompt the agent printed), reads live page text and
presses `screenshot`; the order page shows "Order A7-2041 shipped"; the feed is
filtered by category and back.

Full clip (41 s, 1440x900, H.264 MP4): [`docs/assets/demo.mp4`](docs/assets/demo.mp4)

## How it works

Three hand-built SVG flowcharts of the internals - no runtime JavaScript, no
external images. `python docs/assets/diagrams.py` regenerates them from source.

### One governed path from request to evidence

![WebLens architecture and internal working flow](docs/assets/architecture.svg)

Every entry point - an MCP tool, a dashboard action, a one-shot CLI read or a
background goal - lands in the same `BrowserRuntime`. Who is calling is resolved
first (API key → tenant, MCP bearer token, dashboard sign-in cookie plus `Host` /
`Origin` / CSRF checks), then the runtime enforces the session's tenant and lease,
the pinned domain allowlist, budgets, the approval gate, document freshness and
verification. Wire checks run again where the bytes move: URL/SSRF egress policy,
redirect re-checks, the challenge stop (`blocked`, never solved) and the optional
adblock layer built from local filter lists. Below that sit four engine adapters
behind one interface (`native`, `devtools`, `cdp`, `chromium`) feeding three
outputs - bounded read views, schema extraction and governed actions - and every
answer carries evidence, a document id and generation, and an honest
`semantic_status`.

### One read, one parse: from URL to a bounded view

![The read pipeline](docs/assets/read-pipeline.svg)

Every read view shares the same landing and challenge checks. The view is handed
the page HTML after WebLens' own injected cosmetic `<style>` is stripped, parses
it once (`parse_document()`, an LRU of 3 documents up to 1,000,000 chars) and
reuses that tree; CSS → XPath conversions are memoized. Outputs are bounded by
`max_chars`, `limit` and row limits, and truncation is reported, never silent.
The measured effect of that cache is charted under
[Scraping views](#scraping-views-parse-once-cache).

### Prepare → approve → execute → verify

![The action lifecycle](docs/assets/action-lifecycle.svg)

`browser_action_prepare` never touches the page. It returns `prepared` for
read-only work, and a `waiting_approval` ticket - `action_hash`, single-use
`approval_id`, expiry - for anything that is mutating or sensitive, carries a
verification predicate, or is a click, submit, check or evaluate. A person approves
in `/browser`, or the caller passes the exact ticket pair to
`browser_action_execute`. Execute consumes the ticket atomically, dispatches, then
judges a fresh observation against the predicate: `ok`, `unverified` or `blocked`.
With no predicate a dispatch is reported `unverified`, never `ok`.

## Quick start

```bash
# 1. Install (Python 3.11+). Playwright is an optional extra.
git clone https://github.com/Tusharkapoor-oop/AI-native-browser.git
cd AI-native-browser
pip install ".[browser]"
playwright install chromium
#    Or install straight from git without cloning:
#    pip install "ai-native-browser[browser] @ git+https://github.com/Tusharkapoor-oop/AI-native-browser.git"
#    Contributors (editable + test tools): pip install -e ".[dev,browser]"
#    Windows desktop installer (venv + Chromium + Start Menu shortcut):
#    powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1
#    Linux/macOS installer (venv + Chromium):
#    sh scripts/install.sh        # or: curl -fsSL .../scripts/install.sh | sh
#    Docker (own DevTools engine + distro Chromium, no Playwright):
#    see "Docker and Linux install" below

# 2. One command (Windows): tray icon + live activity dashboard + full browser
#    MCP tools. No env flags needed. If --token / WEBLENS_API_KEYS is unset a
#    one-time sign-in key is generated and printed once on stderr (never in a URL).
weblens tray --port 8765
#    -> WebLens tray: dashboard http://127.0.0.1:8765/browser | MCP .../mcp (profile full)
#    -> one-time sign-in key (shown once, also the MCP bearer token): wl_...
#    On Windows 11 a new tray icon starts inside the notification-area overflow:
#    click ^ near the clock (or the startup balloon), then the accent lens icon;
#    drag it onto the taskbar to pin it. It opens the live dashboard at
#    /browser directly without sign-in on loopback. Copy the MCP URL and the
#    printed key into your LLM client.

# 3. See what the model can be taught: list and print the built-in skills (19 playbooks).
weblens skills
weblens skills browser_apply_to_job

# 4. Optional: let a local model plan and drive the browser itself.
#    Works with Ollama, LM Studio, llama.cpp, vLLM or any OpenAI-compatible API.
#    Set these in the process environment (not .env); leave API_KEY unset locally.
$env:WEBLENS_LLM_BASE_URL = "http://127.0.0.1:11434/v1"   # PowerShell; use export on bash
$env:WEBLENS_LLM_MODEL = "qwen2.5:7b"
$env:WEBLENS_LLM_PROMPT_FORMAT = "text"   # default; "json" for a strict JSON observation
weblens agent "Summarize the first heading" --url https://example.com
#    -> JSON with status (ok / partial / awaiting_approval / blocked / ...),
#       the model's answer (when it replied done), session_id, lease and the
#       per-step record. The model only proposes steps: approvals, verification,
#       allowlist, egress and challenge stops still apply.
#       In an interactive terminal an approval-gated click, submit or sensitive
#       typing prints the exact prepared action and asks before dispatching it,
#       then resumes the same session so the model can finish. Without a TTY
#       the run stops with guidance instead of leaving an unusable ticket.
#       Exit 0 only for ok, 2 when no LLM endpoint is configured, 1 otherwise.
#    Over MCP the same one-call loop is the browser_agent_run tool (profile full),
#    whose result also carries answer.

# Alternative without the tray (any OS): set the flags yourself, then serve.
#    PowerShell: use $env:NAME="value" instead of export.
export WEBLENS_BROWSER_AGENT_ENABLED=true
export WEBLENS_BROWSER_DASHBOARD_ENABLED=true
export WEBLENS_API_KEYS='{"me":"a-long-api-key"}'
weblens serve --http --profile full
#    With the dashboard mounted, the server prints
#    "live activity dashboard: http://127.0.0.1:8765/browser (sign in with your API key)".
#    Add --tray to also place the Windows notification-area icon (requires --http).
weblens serve --http --profile full --tray
```

The `/browser` dashboard includes a live **AI activity** timeline (polling
`/browser/api/activity` every 1.5s) that shows each agent step as it happens:
navigate, scroll (`scroll down 800 px` / `scroll up …`), read (chars, paragraph
count and a redacted excerpt you can click to expand), type/click/submit/select/
press with their target, best-effort intent tags (`email`, `application`,
`sign-in`, `purchase`), prepare, approve, execute with its semantic status,
handoff, challenge detections and adblock counters. Filter chips
(navigate/read/scroll/actions/email/approvals/alerts), a text search box and
click-to-expand excerpts make it easy to follow; on narrow windows the feed
moves to the top, and the page panel has a session screenshot button. On a
loopback bind `weblens tray` lets same-origin browser navigations open the
dashboard as the shared `default` tenant without a sign-in form (cross-site
pages are refused and mutating calls still need CSRF + same-origin `Origin`);
a non-loopback bind never gets local access. The tray icon is drawn as an
accent lens, shows a tooltip, fires a one-time startup balloon pointing at the
overflow `^`, re-registers after an Explorer restart, and only ever holds the
loopback dashboard URL — never API keys or session leases. `weblens tray` is
the one-command quickstart; the explicit `weblens serve --http --tray` form is
opt-in and requires `--http` (`weblens serve --tray` without `--http` exits 2
with a message naming the missing requirements). It needs an interactive
Windows desktop session; if the shell denies `Shell_NotifyIconW` (for example
error 5 in a sandboxed or lower-integrity process) the error is reported and
the HTTP server keeps running without an icon, and icon registration cannot be
verified from a low-integrity automated shell (the tests cover the Win32 call
sequence with fakes).

### Skills for local LLMs

The server ships 19 built-in playbooks (15 browser + 4 research) — connect any
local LLM, scroll and read long pages, follow links, fill forms, complete job
applications, triage and reply to webmail, hand off a login or CAPTCHA, handle
challenges, walk a checkout, run background goals, hand a whole goal to the
built-in decision loop (`browser_agent_run` / `weblens agent`), supervise from
the dashboard, extract structured data from tables and lists, compare pages,
plus evidence-first research and site crawling. Each skill names the exact tools,
ordered steps, verification and the guardrails that never bend (untrusted page
text, no CAPTCHA solving, no credentials typed by the model, approval for
every click and submit, honest `semantic_status`).

- **MCP prompts**: any MCP client (Claude Desktop, Cline, Roo, Continue, or a
  local-model MCP bridge) can `prompts/list` and `prompts/get` them. Browser
  skills are listed only when the browser surface is actually available
  (`--profile full`, browser agent on, stateful tools allowed), so a client is
  never offered a workflow whose tools are absent.
- **CLI for non-MCP local models** (Ollama, LM Studio, llama.cpp):
  `weblens skills` lists them, `weblens skills <name>` prints one as plain
  text, `weblens skills --category browser --json` is machine-readable.
- **Server instructions** point the model at the workflow:
  `browser_session_create` → `browser_navigate` → `browser_observe` →
  `browser_action_prepare` → approval → `browser_action_execute`.

Server instructions also name the one-call helpers `browser_act` (read-only kinds
execute immediately; sensitive or verified actions return an approval ticket),
`browser_find`, `browser_wait`, `browser_extract` and `browser_observe(offset,
limit)` text paging.

See [docs/SKILLS.md](docs/SKILLS.md) for the catalog and local-LLM recipes.

Optional extras: `[browser]` (Playwright), `[pdf]` (PyMuPDF PDF extraction),
`[redis]` (Redis cache backend), `[hybrid]` (local hybrid retrieval), `[dev]`
(pytest, ruff, mypy, pyright, bandit, build).

In an existing install, `weblens setup` installs the optional Playwright package
and Chromium in one step and reports readiness as JSON
(`pip install 'ai-native-browser[browser]'` and `playwright install chromium`
are the manual equivalent; `weblens doctor` reports the detail). Without
Playwright the browser tools still register: `WEBLENS_BROWSER_BACKEND=devtools`
launches a local Chrome/Chromium/Edge over WebLens' own stdlib DevTools client
(no Playwright or Node), and `native` is a static no-JavaScript reader. The
default `chromium` backend needs the Playwright package and reports its
import/launch error when it is missing. `FakeBrowserEngine` is a test seam only,
not a fallback for real work. A default install with the browser flag off keeps
exactly the four read-only core MCP tools. Ready-to-copy MCP client configs
(Claude Desktop, Cline/Roo, Continue, HTTP token) are in
[`examples/clients/`](examples/clients/README.md).

### Docker and Linux install

`scripts/install.sh` is the POSIX counterpart of the Windows installer: it
finds Python 3.11+, creates a private virtual environment under
`${XDG_DATA_HOME:-$HOME/.local/share}/weblens`, installs this checkout (or a
fresh clone when the script is piped), optionally installs Playwright Chromium,
and never edits your shell profile (`--install-dir`, `--skip-browser` and
`--no-playwright` are supported).

The repository also ships a container image:

```bash
export WEBLENS_API_KEYS='{"me":"replace-with-a-long-random-key"}'
docker compose up --build
# MCP        http://127.0.0.1:8765/mcp
# Dashboard  http://127.0.0.1:8765/browser
# Health     http://127.0.0.1:8765/healthz
```

The image runs as a non-root user on `python:3.12-slim-bookworm` with the
distribution's `chromium` package and `WEBLENS_BROWSER_BACKEND=devtools`, so it
needs no Playwright download. The container listens on `0.0.0.0` internally and
refuses to start without `WEBLENS_API_KEYS`; `compose.yaml` publishes the port on
`127.0.0.1` only, drops capabilities and sets `no-new-privileges`. The state
volume is `/data` (`WEBLENS_CACHE_DIR`). The Dockerfile and compose file are
syntax-checked in the test suite; an image build was not run in the development
sandbox (no Docker daemon available), so treat the first `docker compose up
--build` as an unverified build step.

`server.json` is the MCP registry manifest (stdio package, `WEBLENS_MCP_PROFILE`
default `full`); publishing it requires the package to exist on PyPI first.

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
   stylesheets are aborted; a default-on ad/tracker filter also blocks known
   ad/tracker networks, ships a local EasyList/EasyPrivacy-derived snapshot
   (`WEBLENS_BROWSER_ADBLOCK_BUNDLED_LISTS`), supports local EasyList/uBO-style
   filter lists via `WEBLENS_BROWSER_ADBLOCK_FILTER_LISTS` (local files only,
   never downloaded), and hides common ad containers cosmetically. Service
   workers and downloads are disabled;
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
11. **Dashboard** — loopback only, separately enabled, and mounted when the
    browser flag, dashboard flag and an API-key registry exist; the single
    exception is the loopback desktop companion (`weblens tray` on 127.0.0.1 /
    localhost / ::1 with `WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS`), which admits
    same-origin browser navigations as the shared `default` tenant and is
    refused on a non-loopback bind. Otherwise all pages and APIs require bearer
    or `X-API-Key` auth; a browser visitor signs in once at `/browser` and the
    key is exchanged for an opaque, HttpOnly, SameSite=Strict session cookie
    (the key is never stored client-side or put in a URL). APIs also enforce
    Host, Origin (cross-site refused), `X-WebLens-CSRF` and JSON content-type
    gates, including under local access. No page HTML, no remote debugging
    socket, no video streaming. It is a control surface, not a remote desktop.
    Its live AI activity timeline is an in-memory, tenant-scoped, bounded ring
    of redacted step events (never secrets, never written to disk); on Windows
    the opt-in `serve --http --tray` (or one-command `weblens tray`) icon opens
    that dashboard and never carries a key.
12. **Recovery** — the optional task journal stores only secret-free metadata
    (no leases, approval ids, typed values, predicates, cookies or page text;
    URLs are redacted; sensitive action hashes are omitted). A restart fences
    every prior lease and approval and marks any unfinished effect or job
    `uncertain`; nothing is replayed automatically. If the journal is enabled
    but unwritable, dispatch is refused rather than run untracked.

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
| `browser_navigate` | Go to a URL and return a semantic snapshot once the page settles. |
| `browser_observe` | Read the page without acting. `offset`/`limit` page the text; `text_offset`, `next_offset` and `text_truncated` say when more exists. |
| `browser_action_prepare` | Stage an action. Returns `prepared` or `waiting_approval`. |
| `browser_action_execute` | Dispatch a prepared action with its exact approval and verify it. |
| `browser_act` | One-call action: read-only kinds (`scroll`, `hover`, `wait`, `back`, `forward`, `reload`, `read`) execute immediately; sensitive, consequential or verified actions return `waiting_approval` with the same ticket as prepare. |
| `browser_find` | Search the current page for a phrase (`limit` 1-50): bounded text snippets plus matching element `ref`s. |
| `browser_wait` | Poll the current page until `text_contains`, `url_contains` or `selector_present` matches (0-30 s); returns `ok`, `timeout` or `blocked`. |
| `browser_extract` | Apply a declarative CSS extraction schema (nested/mapping fields, `all`/`list`, regex replace) and return structured records. |

### Read-only document views and optional capabilities

These parse the current document with lxml so every engine returns the same
artefact shape; a tool whose capability the active engine lacks returns
`status: "unsupported"` instead of failing.

| Tool | Purpose |
|---|---|
| `browser_html` | Current document HTML (bounded); `selector` returns the outer HTML of the first CSS match. |
| `browser_links` | Links with text, href, rel and internal flag (`limit` bounded); `selector` scopes the search. |
| `browser_markdown` | Deterministic Markdown (`selector`, `main_only`, `links`/`images` toggles); hidden nodes skipped, relative links resolved to http(s). |
| `browser_metadata` | Title, description, canonical, favicon/icons, feeds, author, published/modified dates, language, robots, OpenGraph/Twitter, alternates, JSON-LD and schema.org microdata. |
| `browser_tables` | Tables with headers/rows; `colspan`/`rowspan` expanded, layout tables skipped, `format="csv"` adds CSV text, `selector` scopes extraction. |
| `browser_forms` | Form fields: names, types and labels, never values. |
| `browser_tree` | Lightweight document outline (headings/landmarks/interactive). |
| `browser_structured_data` | JSON-LD blocks. |
| `browser_cookies` | Cookies for the current page with values redacted. |
| `browser_screenshot` | Base64 PNG when the engine renders (chromium/devtools/cdp). |
| `browser_pdf` | Base64 PDF when the engine renders (refused on visible or sensitive pages). |
| `browser_evaluate` | Run one page expression only when `WEBLENS_BROWSER_EVALUATE_ENABLED=true`; always approval-gated like clicks, bounded to 4,000 characters, result returned as bounded JSON. |

After navigation the runtime runs a bounded settle probe: it waits for network
idle and then DOM stability, capped by `WEBLENS_BROWSER_SETTLE_TIMEOUT_S`
(default `2.5` s; `0` returns as soon as DOMContentLoaded fires). Endless
beacons or animations cannot stall a run.

`browser_extract` takes an optional `container` CSS selector, `multiple=true`
for one record per container match, an optional `limit` (1-200), and `fields`
such as `{name, selector, attr, all, type, absolute, regex, group, replace,
limit}` (max 40 fields per level, 24 nesting levels, 20,000 characters per
value). `fields` may also be a name-to-spec mapping, a field may carry nested
`fields` to return a record or, with `all: true`, an array of records, `list`
aliases `all`, `type: "markdown"` shares the `browser_markdown` renderer, and a
string `replace` substitutes every regex match with `$1`-style capture
references. Extraction is read-only: the schema is validated before the page is
touched, a malformed schema returns `browser_action_rejected`, a challenge page
returns `status: "blocked"` without evaluating it, secret fields come back as
`[REDACTED]`, and the usual allowlist and egress checks apply. It does not
infer a schema from the page. Full schema details are in
[`docs/BROWSER.md`](docs/BROWSER.md#structured-extraction).

### Whole tasks in the background

| Tool | Purpose |
|---|---|
| `browser_goal_run` | Submit an ordered step plan, get a `job_id` back immediately. |
| `browser_goal_status` | Poll the job: per-step dispatch and verification. |
| `browser_goal_list` | This tenant's jobs, newest first. |
| `browser_goal_cancel` | Cancel a job and close its session. |
| `browser_agent_run` | Run one bounded goal → plan → act loop with the model configured by `WEBLENS_LLM_*` and return the loop summary (including the model's `answer` when it replied done) in one call. |

`browser_agent_run` creates a session when none is given (optional start `url`,
narrow `allowed_domains`), delegates to the same bounded decision loop and keeps
every runtime rule: state-changing steps still pause as `awaiting_approval` with
a ticket, a challenge stops the run as `blocked`, and the per-session allowlist
and egress proxy still apply. When neither `WEBLENS_LLM_BASE_URL` nor
`WEBLENS_LLM_MODEL` is set it returns `status: "not_configured"` with guidance
**without creating a session**. `close_on_finish` defaults to `true`; paused
statuses (`awaiting_approval`, `awaiting_human`, `uncertain`, `needs_review`)
always leave the session open so a human or the client can finish it. The
`weblens agent "<goal>"` CLI command runs the same code path without a server.
On an interactive terminal an `awaiting_approval` stop prompts for that exact
prepared action (`kind` and target, with untrusted text flattened to one
printable line), executes it through the runtime's approval binding on `y`, and
resumes the same session so the model can continue; declining or running
without a TTY stops with guidance and dispatches nothing. Both default to the
`text` prompt format (compact readable observation lines for small local
models; set `WEBLENS_LLM_PROMPT_FORMAT=json` for the strict JSON observation)
and return the model's `answer` when a `{"done": true, "answer": ...}` reply
ends the loop (`""` when none was given; a numeric answer such as `45` is
accepted and stringified). A malformed model reply is still a hard stop, but
the loop reports the adapter's fixed reason (for example `provider failed:
ProviderReplyError: provider response was not valid JSON`) instead of only the
exception type, without ever echoing model output or credentials.

### One-shot CLI read (no model, no server)

`weblens page URL` opens one isolated governed session, prints a single bounded
view and exits:

```powershell
weblens page https://example.com --view text
weblens page https://example.com --view tables --pretty
weblens page https://example.com --backend native --view metadata
weblens page https://example.com --backend devtools --view links --limit 50 --domain example.com
weblens page https://example.com --screenshot shot.png   # chromium/cdp/devtools only
weblens page https://example.com --eval "document.title" # needs WEBLENS_BROWSER_EVALUATE_ENABLED=true
```

`--view` is one of `text` (default), `observe`, `html`, `links`, `metadata`,
`tables`, `forms`, `tree`, `structured-data` or `cookies`; `--backend` picks
`chromium`, `native`, `cdp` or `devtools`; `--cdp-url`, `--domain`,
`--max-chars`, `--limit`, `--eval`, `--screenshot PATH` and `--pdf PATH` map to
the same runtime rules as the MCP tools, and passing `--eval` is the explicit
approval for that one expression. Exit codes: `0` for `ok`, `1` for every other
status.

### Manual takeover (handoff)

| Tool | Purpose |
|---|---|
| `browser_handoff_begin` | Pause the agent and hand the page to a human operator holding the same lease. |
| `browser_handoff_end` | Resume the agent and invalidate prepared actions from before the takeover. |

A handoff auto-expires after `WEBLENS_BROWSER_HANDOFF_TTL_S` (default 300s). While
active, agent navigation, preparation and dispatch are refused. The browser stays
headless unless `WEBLENS_BROWSER_VISIBLE=true`. The runtime never solves a
challenge or enters a secret for the operator.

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
| `awaiting_human` | The operator took the page over manually; the job paused without closing the session. |
| `blocked` | A bot wall or challenge stopped the run. |
| `failed` | A step raised; the job stopped there. |
| `cancelled` | Cancelled by the caller, or the session died mid-run. |

## Crash recovery journal

Set `WEBLENS_BROWSER_JOURNAL_ENABLED=true` to write secret-free recovery metadata
(default off). An effect is recorded as `intent` before dispatch, then
`dispatched` with a terminal outcome; background jobs record lifecycle metadata
without goal text. On the next start, any unfinished effect or job is marked
`uncertain` and returned by `BrowserRuntime.recovery_report(tenant)`. Prior
leases and approvals are fenced, never persisted. There is no automatic replay:
an uncertain effect waits for a new semantic decision. Retention is bounded
(`WEBLENS_BROWSER_JOURNAL_MAX_ENTRIES`, default 500), compaction is atomic, and a
torn final JSONL line is tolerated. If the journal is enabled but cannot be
written before dispatch, the action is refused.

## Provider-neutral decision loop

`weblens.browser.decision.run_decision_loop` is a bounded loop around the same
runtime primitives, so an HTTP LLM, a local model or a deterministic script can
drive a task without getting authority over the browser. `browser/agent.py`
wraps it with LLM environment handling and session lifecycle for the
`weblens agent "<goal>"` CLI command and the MCP `browser_agent_run` tool:

```python
from weblens.browser.decision import CallableProvider, Decision, run_decision_loop

async def propose(ctx):
    # ctx.observation is already redacted and injection-labelled
    return Decision(url="https://example.com/login", text_contains="Sign in")

result = await run_decision_loop(
    runtime, tenant, sid, lease, "log in", CallableProvider(propose)
)
```

A proposal is data. The loop stops with `awaiting_approval` and a ticket (never
approving its own click/submit/sensitive typing), stops with `blocked` on a
challenge, `partial` on an unobserved predicate (unless the description starts
with `optional:`), and refuses to start with `needs_review` while the journal
reports uncertain work for the tenant until `review_acknowledged=True`. It is
capped by `max_decisions` (`budget_exhausted`), stops with `stalled` when a weak
model proposes the same step four times in a row instead of burning the rest of
the budget on a loop, and pauses for manual handoff. An unknown action kind
fails closed with the list of allowed kinds, and a provider failure keeps the
adapter's own bounded reason (`ProviderReplyError`) while arbitrary provider
exceptions stay type-name only. Provider credentials stay with the provider and
never reach the browser, observations, evidence or logs.

## Watching it

With `WEBLENS_BROWSER_DASHBOARD_ENABLED=true` and a key registry, or with
`weblens tray` on a loopback bind (`WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS`,
which admits same-origin navigations as the shared `default` tenant so the tray
click opens the live feed without sign-in):

- `GET /browser` — session list, approvals panel, current URL, page text,
  challenge badge, live **AI activity** timeline (filter chips including
  `email`, search, live on/off, click-to-expand excerpts) and a session
  screenshot button. Opened in a browser without a key (and without loopback
  local access), it serves the static sign-in form and `POST /browser/api/login`
  exchanges the API key for an opaque HttpOnly, SameSite=Strict cookie;
  `POST /browser/api/logout` revokes it.
- `GET /browser/api/sessions`
- `POST /browser/api/observe`
- `GET /browser/api/approvals`
- `POST /browser/api/handoff/begin`, `POST /browser/api/handoff/end` — explicit
  manual takeover by the session lease holder.
- `POST /browser/api/execute` — execute an already prepared action.
- `POST /browser/api/screenshot` — PNG (JSON body), when the adapter renders one.
  Refused while secret fields exist or a sensitive action is pending.

Every dashboard call needs a valid API key (on loopback, `weblens tray`'s
local access admits same-origin navigations as the `default` tenant instead; a
cross-origin `Origin` or `Sec-Fetch-Site: cross-site` is still refused);
mutating calls also need `X-WebLens-CSRF`, a same-origin `Origin`, and a JSON
body. Local access is refused on a non-loopback bind (exit 2). The `Host`
header is checked against `WEBLENS_ALLOWED_HOSTS`, closing the DNS-rebinding
path into a loopback listener. The MCP HTTP auth middleware hands `/browser` and its
subpaths to that dashboard gate (refusing traversal, dot segments and duplicate
slashes), so the sign-in form is reachable without an API-key header while
every other HTTP route still needs the MCP credential.

The dashboard is watch/approve-only: it cannot prepare an arbitrary action or run
free-form page JavaScript.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `WEBLENS_BROWSER_AGENT_ENABLED` | `false` | Master switch. Off means no browser tools at all. |
| `WEBLENS_BROWSER_DASHBOARD_ENABLED` | `false` | Serve `/browser`. Requires the agent switch. |
| `WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS` | `false` | Loopback-only key-less dashboard for `weblens tray` (admits same-origin navigations as the `default` tenant; refused on a non-loopback bind). |
| `WEBLENS_BROWSER_BACKGROUND_JOBS` | `true` | Expose the optional `browser_goal_*` tools with the browser surface. |
| `WEBLENS_BROWSER_BACKEND` | `chromium` | Engine behind governed sessions: `chromium` (Playwright launch), `devtools` (WebLens' own live engine: launches a local Chrome/Chromium/Edge and speaks the DevTools Protocol over a stdlib WebSocket; no Playwright/Node), `native` (static HTTP+lxml, no JavaScript), or `cdp` (attach to a loopback Chrome debugging port). |
| `WEBLENS_BROWSER_CDP_URL` | empty | Loopback CDP endpoint for `browser_backend=cdp` (for example `http://127.0.0.1:9222`). Non-loopback, credential-bearing or port-less values are refused. |
| `WEBLENS_BROWSER_EXECUTABLE` | empty | Chrome/Chromium/Edge binary for `browser_backend=devtools`. Empty auto-discovers a Playwright-downloaded Chromium build, then system Chrome/Chromium/Edge. |
| `WEBLENS_BROWSER_EVALUATE_ENABLED` | `false` | Allow `browser_evaluate`, `browser_act(kind='evaluate')` and `weblens page --eval`. Always approval-gated, capped at 4,000 characters, unavailable on `native`. |
| `WEBLENS_BROWSER_MAX_SESSIONS_PER_TENANT` | `4` | Concurrent sessions per tenant. |
| `WEBLENS_BROWSER_SESSION_IDLE_S` | `600` | Idle seconds before a session is reclaimed. |
| `WEBLENS_BROWSER_ACTION_TTL_S` | `60` | Approval lifetime. |
| `WEBLENS_BROWSER_MAX_STEPS` | `40` | Navigations per session, and steps per goal. |
| `WEBLENS_BROWSER_MAX_TYPED_BYTES` | `4096` | Total typed bytes per session. |
| `WEBLENS_BROWSER_MAX_TEXT_CHARS` | `8000` | Page text returned per observation. |
| `WEBLENS_BROWSER_TIMEOUT_S` | `20` | Per-action browser timeout. |
| `WEBLENS_BROWSER_SETTLE_TIMEOUT_S` | `2.5` | Cap for the post-navigation settle probe (network idle, then DOM stability; 0-15). `0` disables the probe. |
| `WEBLENS_BROWSER_VERIFY_TIMEOUT_S` | `1.0` | Bounded wait for a post-condition after dispatch. |
| `WEBLENS_BROWSER_VISIBLE` | `false` | Launch a visible window for manual takeover; default is headless. |
| `WEBLENS_BROWSER_HANDOFF_ENABLED` | `true` | Allow explicit manual takeover by the lease holder. |
| `WEBLENS_BROWSER_HANDOFF_TTL_S` | `300` | Takeover auto-expiry. |
| `WEBLENS_BROWSER_JOURNAL_ENABLED` | `false` | Write secret-free crash/restart recovery metadata. |
| `WEBLENS_BROWSER_JOURNAL_PATH` | `<cache_dir>/browser_journal.jsonl` | Journal path when enabled. |
| `WEBLENS_BROWSER_JOURNAL_MAX_ENTRIES` | `500` | Retention cap for resolved journal entries. |
| `WEBLENS_BROWSER_ADBLOCK_ENABLED` | `true` | Abort requests to known ad/tracker hosts (content filter, not CAPTCHA bypass). |
| `WEBLENS_BROWSER_ADBLOCK_COSMETIC` | `true` | Inject conservative CSS to hide common ad containers. |
| `WEBLENS_BROWSER_ADBLOCK_BUNDLED_LISTS` | `true` | Load the bundled EasyList/EasyPrivacy-derived snapshot (local package data). |
| `WEBLENS_BROWSER_ADBLOCK_EXTRA_DOMAINS` | empty | Extra blocked host suffixes (comma/whitespace separated). |
| `WEBLENS_BROWSER_ADBLOCK_ALLOW_DOMAINS` | empty | Host suffixes exempt from the filter. |
| `WEBLENS_BROWSER_ADBLOCK_FILTER_LISTS` | empty | Local EasyList/uBO-style filter-list paths (newline/semicolon/comma separated; disk only, bounded). |
| `WEBLENS_LLM_BASE_URL` | unset | OpenAI-compatible endpoint for `weblens agent` / `browser_agent_run` (process env, not `.env`). |
| `WEBLENS_LLM_MODEL` | unset | Model name for the goal runner. Either this or `WEBLENS_LLM_BASE_URL` must be set. |
| `WEBLENS_LLM_API_KEY` | unset | Optional bearer key for hosted endpoints; never printed or sent to the browser. |
| `WEBLENS_LLM_TIMEOUT_S` | `30` | Per-decision request timeout for the provider. |
| `WEBLENS_LLM_PROMPT_FORMAT` | `text` | Observation layout sent to the model: `text` (compact readable lines) or `json` (strict JSON). |
| `WEBLENS_LLM_PROVIDER` | `openai` | Provider preset or wire format: `openai`, `openrouter`, `groq`, `mistral`, `ollama`, `anthropic`, `gemini`, `azure`, `cohere`, `local`/`vllm`/`lmstudio`/`llamacpp`. Selects the default endpoint and request/response wire. |
| `WEBLENS_LLM_API_VERSION` | empty | Optional `api-version` for Azure OpenAI deployments. |

See [.env.example](.env.example).

## Tests

```bash
# offline suite (fake engine, adversarial contracts, fuzz, injection, recovery, decision loop)
pytest tests

# coverage gate used by CI/local validation
pytest tests --cov=weblens --cov-report=term-missing --cov-fail-under=90

# real headless Chromium (needs `playwright install chromium`)
WEBLENS_LIVE_BROWSER=1 pytest tests/test_browser_optional.py \
    tests/test_browser_live_security.py tests/test_browser_hostile_live.py \
    tests/test_browser_dashboard_live.py tests/test_browser_adblock_live.py
```

The suite covers the real engine against a stub Playwright (proxy wiring, context
hardening, route handler, action dispatch), contract tests for approvals,
replay/rebinding/expiry, DOM drift, lease fencing, tenant isolation, redaction,
injection boundaries, handoff, crash/restart recovery, the provider-neutral
decision loop, the OpenAI-compatible provider adapter (malformed output,
decision JSON wrapped in short prose, numeric answers, strict field types,
credential isolation, bounded retries against a mock transport), interactive
approval and resume in `weblens agent`,
readiness diagnostics, the MCP surface, dashboard auth, and hypothesis fuzzing.
`test_browser_hostile_live.py` runs a local fixture server in real Chromium and
covers delayed verification, navigation invalidation, DOM drift, challenge
`blocked`, injection labelling, secret-field redaction with screenshot refusal,
download rejection, blocked subresources and expired approvals. The opt-in tray
and loopback local-access dashboard are covered by `test_tray.py`,
`test_tray_desktop.py`, `test_browser_dashboard.py` and `test_browser_activity.py`;
the one-call goal runner (`weblens agent` and `browser_agent_run`) by
`test_browser_agent.py`; declarative extraction, `observe(offset, limit)`
paging, `find`, `wait_for`, one-call `act` and the post-load settle probe by
`test_browser_extract.py` and `test_browser_engine.py`; the local-LLM skill
catalog, CLI and MCP prompts by `test_skills.py`; and
`test_browser_dashboard_live.py` drives the real dashboard (activity feed, email
chip, screenshot button) in Chromium. `test_browser_native.py` covers the
static engine, backend selection and the loopback CDP guard;
`test_cli_page.py` the one-shot `weblens page` command;
`test_browser_devtools_transport.py` the stdlib WebSocket/CDP transport;
`test_browser_devtools_engine.py` the devtools engine's policy decisions plus
opt-in live browser tests against a loopback fixture; and
`test_browser_providers.py` the provider wires (openai/azure/anthropic/gemini/
ollama/cohere) against a mock transport. LIVE tests are skipped — not silently
passed — when Chromium is unavailable.

## Benchmark

`benchmarks/browser_benchmark.py` runs 30 seeded deterministic local-fixture
tasks per scenario per arm against a single `127.0.0.1` origin: the governed
runtime versus a direct Playwright script. Both controllers are scripted
(tokens = 0), the browser is warm, one warm-up round is discarded, and the arms
run in alternating order by seed. Environment: Python 3.14.0,
Windows-11-10.0.26300-SP0, Playwright 1.65.3. The latest results are in
`benchmarks/results/browser_benchmark.md` and `.json`.

| scenario | metric | governed | naive Playwright |
| --- | --- | --- | --- |
| read | verified completion / false success | 100% / 0% | 100% / 0% |
| read | p50 / p95 latency | 705.5 / 835.3 ms | 303.0 / 425.3 ms |
| form | verified completion / false success | 100% / 0% | 100% / 0% |
| form | p50 / p95 latency | 1233.5 / 1432.6 ms | 708.3 / 982.8 ms |
| search_click | verified completion / false success | 100% / 0% | 100% / 0% |
| search_click | p50 / p95 latency | 891.7 / 1164.3 ms | 455.0 / 605.7 ms |
| drift_safety | clicked post-consent replacement target | 0% | 100% |
| drift_safety | stale action refused after target replacement | 100% | 0% |
| crash_recovery | fresh runtime did not replay interrupted effect | 100% (1.0 posts) | 0% (2.0 posts) |
| crash_recovery | interrupted effect surfaced | 100% | n/a (no journal) |

```bash
python benchmarks/browser_benchmark.py --seeds 30
```

Scope: deterministic local fixtures only, not BrowserGym/WebArena and not a
comparison against an equally capable Playwright framework. The naive arm is
deliberately written without a DOM-drift check or a journal, and its recovery
arm is a scripted full rerun from the start; the drift and recovery rows
therefore demonstrate governed mechanisms, not measured failure rates of an
alternative system. The false-success column is 0 by construction because no
fixture injects a false success. Both arms completed read/form/search at 100%
and the naive script was faster there. Governance adds per-task latency and, in
these fixtures, refuses the replaced target and surfaces an interrupted effect
without replaying it. No comparative leadership claim is made.

### Engine benchmark (native vs devtools vs Chromium)

`benchmarks/engine_benchmark.py` drives the same governed `BrowserRuntime`
against one loopback fixture origin (`static`, `redirect`, `js_app`, `large`)
with adblock disabled and tokens = 0, and records warm navigate p50/p95 plus
the text each engine returns. Latest result:
`benchmarks/results/2026-12-27_engine_benchmark.json` (Windows 11, CPython
3.14.0, Playwright 1.65.3, 10 runs per scenario per engine, warm-up discarded).

| engine | static p50 ms | redirect p50 ms | js_app p50 ms | js_app text chars | JS text visible |
| --- | --- | --- | --- | --- | --- |
| native (no browser) | 17.3 | 40.4 | 14.1 | 7 (`loading`) | **no** |
| devtools (own engine, no Playwright) | 380.2 | 404.6 | 357.4 | 95 | **yes** |
| chromium (Playwright) | 879.4 | 878.1 | 852.0 | 95 | **yes** |

Cold first navigate (launch included): native 945.3 ms, devtools 424.8 ms,
chromium 1507.9 ms. The `cdp` arm is skipped unless `--cdp-url` is passed.
Scope: one loopback origin, one machine, shared local test load; indicative
only, not a conformance score. The devtools `large` row had one 6.8 s outlier
out of 10 runs, so treat its tail latency as noisy.

### Scraping views (parse-once cache)

![Measured scraping-view p50 before and after the parse-once cache](docs/assets/benchmark-p50.svg)

`benchmarks/scraping_benchmark.py` drives the same governed runtime against one
loopback fixture origin and times read-only views per engine: article
`markdown`, `links` and `metadata` (2,045 B page), `extract_catalog` over a
200-card catalog, and `large_markdown` over a 41 KB page. On this fixture the
shared `parse_document()` tree and memoized CSS → XPath selectors cut p50 view
time from 16.9-24.5 ms to 0.7-9.9 ms on the article views, from 202.4-249.7 ms
to 13.8-18.4 ms on `extract_catalog`, and from 212.8-223.4 ms to 16.4-22.2 ms
on `large_markdown`. Cold first navigation (launch included) was 1455.3 ms
(`native`), 383.8 ms (`devtools`) and 1017.7 ms (`chromium`), versus 1651.2 /
448.6 / 1059.4 ms before. All 10/10 runs and 10/10 fixture checks passed for
every view in both reports.

Scope: one Windows machine, one loopback origin, 10 runs per scenario, adblock
off, tokens = 0, no model called. `native` runs no JavaScript; `devtools` and
`chromium` are real browsers. These are not claims about other sites, engines
or products. Source:
`benchmarks/results/2026-12-27_scraping_benchmark_optimized.md` (baseline:
`2026-12-27_scraping_benchmark.md`). The chart is generated from those two
files by `python docs/assets/benchmark_chart.py`, which refuses to draw unless
every row passed 10/10 runs and 10/10 checks in both.

## Code map

| File | Role |
|---|---|
| `src/weblens/browser/engine.py` | `BrowserAdapter` protocol, hardened real Chromium engine, pinned egress proxy, deterministic fake. |
| `src/weblens/browser/native.py` | `NativeEngine`: WebLens' static HTTP + lxml reader (no JS, per-hop SSRF checks, adblock, challenge detection, link following). |
| `src/weblens/browser/cdp.py` | `CDPEngine`: attaches to an operator-started loopback Chrome debugging port; loopback endpoint validation. |
| `src/weblens/browser/devtools.py` | Stdlib RFC 6455 WebSocket client, DevTools JSON-RPC connection and Chrome/Chromium/Edge launcher. |
| `src/weblens/browser/devtools_engine.py` | `DevToolsEngine`: WebLens' own live engine (launches the local browser, CDP Fetch policy interception, adblock, settle probe, snapshot, actions, screenshot/PDF/cookies). |
| `src/weblens/browser/pagemeta.py` | lxml document helpers shared by the document getter tools so every engine returns the same shape. |
| `src/weblens/browser/runtime.py` | Sessions, tenants, leases/epochs, budgets, approvals, staleness, verification, evidence, `observe` paging, `find`, `wait_for`, `extract` and one-call `act`. |
| `src/weblens/browser/extract.py` | Declarative CSS extraction schema (`extract_from_html`, validation, transforms, `[REDACTED]` secret handling). |
| `src/weblens/browser/jobs.py` | Background goal runner; stops on `awaiting_approval`/blocked/unverified. |
| `src/weblens/browser/journal.py` | Secret-free JSONL task journal and uncertain-effect recovery report. |
| `src/weblens/browser/decision.py` | Provider-neutral bounded decision loop (no self-approval). |
| `src/weblens/browser/agent.py` | One-call goal runner shared by `weblens agent` and `browser_agent_run`; LLM env check, session lifecycle, provider ownership. |
| `src/weblens/browser/providers.py` | OpenAI-compatible decision provider adapter (strict JSON, bounded retries, credential isolation). |
| `src/weblens/browser/readiness.py` | Side-effect-light browser-stack readiness diagnostics for `weblens doctor`. |
| `src/weblens/browser/dashboard.py` | Authenticated Starlette watch/approve/handoff surface, live activity feed and loopback local access. |
| `src/weblens/browser/redaction.py` | Shared secret-value redaction and secret-field detection. |
| `src/weblens/tray.py` | Opt-in Windows notification-area icon (ctypes only): drawn lens icon, balloon, tooltip, TaskbarCreated re-add, URL, menu, launcher, Quit bridge. |
| `src/weblens/skills.py` | Built-in skill catalog (agent playbooks) exposed as MCP prompts and `weblens skills`. |
| `src/weblens/mcp_server.py` | `_install_browser_tools` — opt-in MCP registration; `_install_skill_prompts` — skill prompts. |
| `src/weblens/net/browser_proxy.py` | Loopback egress proxy used by Chromium. |
| `src/weblens/net/ssrf.py` | Destination policy / blocked IP rules. |
| `benchmarks/browser_benchmark.py` | Seeded governed-vs-naive local benchmark. |
| `benchmarks/engine_benchmark.py` | Governed per-engine benchmark (native vs devtools vs Chromium). |

## What it will not do

It does not solve CAPTCHAs or bypass challenges, does not reuse an existing
Chrome profile, does not execute downloads, does not intercept TLS, and does not
give unrestricted desktop control. A challenge is reported as `blocked`; it is
never worked around. The legacy fetch/search path keeps an optional
`captcha_solver_hook` on `SafeFetcher`; the governed browser never calls that
hook, and it is not reachable from browser tools. WebLens has no from-scratch
JavaScript engine or layout engine: JavaScript is executed by the browser
(Playwright Chromium, a locally launched Chrome/Chromium/Edge via `devtools`, or
the operator's Chrome via `cdp`), never by WebLens, and it does not expose a
CDP, WebDriver or BiDi server. The `native` engine is an honest static reader
and warns `static_shell` on script-only pages. OS-level desktop automation
(OSWorld-style) is deliberately out of scope for this package.

## Status and known limits

This is a working v0.3.0 implementation, not a claim of comparative leadership.

- Core runtime, egress hardening, approval binding, goal runner, handoff,
  dashboard (with the live AI activity timeline), tray companion (drawn lens
  icon, startup balloon, TaskbarCreated re-add), loopback local-access
  dashboard for `weblens tray`, skill catalog / MCP prompts (19 playbooks),
  redaction, MCP surface, secret-free
  crash recovery journal,
  provider-neutral bounded decision loop, one-call goal runner (`weblens agent`
  and `browser_agent_run`, returning the model's `answer` on `done`; the CLI
  prompts and resumes on an interactive approval), OpenAI-compatible decision
  provider (`weblens.browser.providers`, text prompt format by default,
  `WEBLENS_LLM_PROMPT_FORMAT` to select `json`, prose-wrapped JSON and numeric
  answers tolerated), readiness
  diagnostics
  (`weblens.browser.readiness`, surfaced by `weblens doctor`), and the offline
  + live Chromium suites (including independent adversarial and hostile-fixture
  suites) are implemented. Declarative CSS extraction (`browser_extract`,
  `browser/extract.py`), `observe` text paging, `browser_find`, `browser_wait`,
  one-call `browser_act`, a bounded post-navigation settle probe
  (`WEBLENS_BROWSER_SETTLE_TIMEOUT_S`, default 2.5 s) and `weblens setup` are
  included. Four engine backends (`chromium`, `devtools`, `native`, `cdp`),
  read-only document getter tools (`browser_html`, `browser_links`,
  `browser_metadata`, `browser_tables`, `browser_forms`, `browser_tree`,
  `browser_structured_data`, `browser_cookies`, `browser_screenshot`,
  `browser_pdf`), scraping views (`browser_markdown`, CSV tables with span
  expansion, selector-scoped links/HTML/tables, richer metadata with
  JSON-LD/microdata/icons/feeds, nested/mapping `browser_extract` schemas),
  opt-in approval-gated `browser_evaluate`, the one-shot `weblens page` CLI
  read, multi-provider LLM wires (`openai`, `azure`, `anthropic`, `gemini`,
  `ollama`, `cohere`) and the engine benchmark are also included.
- `weblens doctor` reports a `browser_readiness` block (status, missing
  dependencies with install hints, journal/temp-dir writability, dashboard
  mountability) without launching a browser or creating directories, plus an
  `llm` block (`configured`, credential-free `base_url`, `model`,
  `api_key_set`, `prompt_format`, and a setup hint when unconfigured). URL
  userinfo, queries and fragments are stripped, so a token pasted into a URL
  never appears in diagnostics.
- **Structured extraction is declarative and bounded.** `browser_extract` reads
  the rendered DOM with a supplied CSS schema (nested/mapping `fields`, `all`/
  `list`, regex `replace`, max 40 fields per level, 24 nesting levels, 200
  records, 20,000 characters per value); it does not infer a schema from the
  page.
  Fields matching secret patterns come back as `[REDACTED]`, and challenge
  pages return `blocked` without running the schema.
- Background goals from `browser_goal_run` still take an explicit ordered step
  plan; the decision loop (`weblens agent`, `browser_agent_run`, or the Python
  API) is the free-form alternative. Any OpenAI-compatible endpoint (hosted or
  local: Ollama, vLLM, LM Studio, llama.cpp) can drive it via
  `OpenAICompatibleProvider`; no specific model is bundled or required, and the
  LLM endpoint must be configured by the user. `examples/provider_openai.py`
  is a runnable script. The decision loop and agent layer are covered by tests
  with scripted/fake providers. Live local-model evidence with two small
  quantized Qwen2.5 models through llama.cpp is recorded in
  [`docs/PRODUCTION.md`](docs/PRODUCTION.md) (a correct read answer, an
  approval-gated click, and a scroll loop that motivated the `stalled` guard).
  It is a small capability check, not a comparative benchmark; no hosted model
  has been evaluated end-to-end.
- A seeded deterministic local benchmark (`benchmarks/browser_benchmark.py`,
  30 runs per scenario per arm) is published in `benchmarks/results/` and
  compared against a direct Playwright script whose drift and recovery arms are
  designed mechanism checks (no drift check, no journal, scripted rerun), so
  those rows are not a general capability comparison. External evaluations
  (BrowserGym/WebArena-style, real hosted/local LLM end-to-end, OSWorld) have
  not been run, so treat cross-system speed or success-rate comparisons as
  unmeasured. `benchmarks/browser_smoke.py` is a smoke harness, not a
  comparative benchmark.
- Production validation evidence (lint, types, static security analysis,
  coverage gate, offline + live suites, wheel build and fresh-venv install) is
  recorded in `docs/PRODUCTION.md`. Limits that remain open are listed there.

## More documentation

- [`docs/BROWSER.md`](docs/BROWSER.md) - the full governed-browser reference
  (engine backends, safety model, adblock, tools, skills, configuration).
- [`docs/BROWSER_SECURITY_AUDIT.md`](docs/BROWSER_SECURITY_AUDIT.md) - security
  review, adversarial rounds and residual risk, including the engine backends
  and the `browser_evaluate` gate.
- [`docs/DESIGN_BLUEPRINT.md`](docs/DESIGN_BLUEPRINT.md) - architecture and
  delivery stages, including the WebLens-owned engine backends.
- [`docs/PRODUCTION.md`](docs/PRODUCTION.md) - validation evidence and known
  limits.
- [`docs/MEASUREMENTS.md`](docs/MEASUREMENTS.md) - measured results, including
  the per-engine benchmark (`benchmarks/engine_benchmark.py`).
- [`docs/COMPARISON.md`](docs/COMPARISON.md) - category comparison and the
  Blood Browser comparison that motivated the `devtools`/`native` engine work.
- [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) - honest boundaries and
  non-claims.
- [`docs/ROADMAP.md`](docs/ROADMAP.md) - post-comparison engine breadth and
  deferred work.
- [`docs/assets/`](docs/assets/) - the screenshots, demo clip and SVG flowcharts
  used in this README, plus `diagrams.py` which regenerates the SVGs.

## License

MIT — see [LICENSE](LICENSE). Derived from the WebLens engine.
