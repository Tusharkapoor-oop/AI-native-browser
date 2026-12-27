# Browser (opt-in, headless)

A standalone browser for agents: it does web tasks in the background, never
opens a window on your desktop, never takes focus, and can be watched on demand
at `http://127.0.0.1:<port>/browser`.

It is **off by default**. Nothing in this document is active until you set
`WEBLENS_BROWSER_AGENT_ENABLED=true`.

## What it does that a plain fetch cannot

A fetcher reads one document. This drives a real browser: click, type, submit,
wait for JavaScript, walk a multi-page flow, and then **prove** what happened.
Every dispatched action reports one of three `semantic_status` verdicts, and
only these three:

| `semantic_status` | Meaning |
|---|---|
| `ok` | The action dispatched **and** its post-condition was observed. |
| `unverified` | The action dispatched; nothing proved it worked. |
| `blocked` | A bot wall or challenge was detected. Not success. |

`waiting_approval`, `awaiting_human`, `needs_review` and `stalled` are separate
control/loop statuses, not a fourth action verdict. There is no "success"
without evidence. That is the whole design.

## Enable it

On Windows, one command starts the browser tools, the loopback live activity
dashboard, the tray icon and the full MCP profile:

```powershell
weblens tray --port 8765
```

It enables the browser agent and the dashboard in memory, defaults the profile
to `full`, and uses `--token` / `WEBLENS_API_KEYS` when set or otherwise
generates a one-time key printed once on stderr (never put in a URL). The key is
also the MCP bearer token; on a loopback bind the dashboard itself opens without
sign-in.

To install for a Windows desktop (virtual environment, browser extra, Chromium,
Start Menu shortcut) run this from a checkout:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1
```

To let a local model plan and drive the browser itself, point WebLens at any
OpenAI-compatible endpoint and run one goal (no server needed):

```powershell
$env:WEBLENS_LLM_BASE_URL = 'http://127.0.0.1:11434/v1'   # Ollama example
$env:WEBLENS_LLM_MODEL = 'qwen2.5:7b'
weblens agent "Summarize the first heading" --url https://example.com
```

`weblens agent` enables the browser for that process only (nothing is written to
`.env`), creates a session for the `default` tenant, runs the same bounded
decision loop described below and prints its JSON status and step record. It
exits `0` only for `ok`, `2` when no LLM endpoint is configured (before creating
any session) and `1` for every other status. `--domain example.com` narrows the
allowlist, `--max-decisions N` caps the run, and `--review-acknowledged`
confirms a `needs_review` recovery report was read.

When the loop pauses as `awaiting_approval` and stdin is an interactive
terminal, `weblens agent` prints the exact prepared action (`kind`, target and
remaining ticket lifetime, with untrusted text flattened to one printable
line) and the model's stated reason, asks `Approve and execute this exact
action? [y/N]`, dispatches through the runtime's approval binding only on `y`,
and resumes the same session so the model can finish the goal (up to 50
approvals per run). Declining, a failed dispatch or a non-interactive stdin
stops with a short explanation instead of silently leaving a ticket no live
process can honour; nothing is dispatched without the `y`.

For a one-shot read with no model and no server, `weblens page` opens one
isolated governed session, prints a single bounded view and exits:

```powershell
weblens page https://example.com --view text
weblens page https://example.com --view markdown --main-only --pretty
weblens page https://example.com --view tables --table-format csv --pretty
weblens page https://example.com --backend native --view metadata
weblens page https://example.com --view links --limit 50 --domain example.com
weblens page https://example.com --screenshot shot.png   # chromium/cdp/devtools only
weblens page https://example.com --eval "document.title" # needs WEBLENS_BROWSER_EVALUATE_ENABLED=true
```

`--view` is one of `text` (default), `observe`, `markdown`, `html`, `links`,
`metadata`, `tables`, `forms`, `tree`, `structured-data` or `cookies`.
`--backend` (`chromium`/`native`/`cdp`/`devtools`), `--cdp-url`, `--domain`,
`--max-chars`, `--limit`, `--eval`, `--screenshot PATH` and `--pdf PATH` map to
the same runtime rules as the MCP tools; passing `--eval` is the explicit
approval for that one expression. `--selector CSS` scopes the
`html`/`links`/`tables`/`markdown` views to one subtree, `--main-only`,
`--no-links` and `--no-images` tune the `markdown` view, and `--table-format
json|csv` adds CSV text to the `tables` view. Exit codes: `0` for `ok`, `1` for `blocked` or a runtime refusal
(the message is printed on stderr), `2` for invalid configuration, browsing
disabled, or `--eval` while evaluate is disabled or the expression is empty or
over 4,000 characters.

Or opt in by hand on any platform:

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
pip install 'ai-native-browser[browser]'   # canonical dev tree: 'weblens[browser]'
playwright install chromium
# or one command: installs the package when absent, downloads Chromium and
# reports readiness as JSON
weblens setup
```

Without a usable Playwright Chromium build, the `chromium` backend's browser
tools still register (the tool surface does not change at runtime), but opening
a page fails with the Playwright import/launch error rather than silently
falling back to a non-JavaScript fetcher. `weblens doctor` reports
`browser_agent.playwright_installed`, `browser_agent.chromium_available`,
`browser_agent.backend`, `browser_agent.engine_ready` and a `browser_readiness`
block with the install hints. The deterministic `FakeBrowserEngine` is a test
seam only and is never selected for real sessions.

### Engine backends

`WEBLENS_BROWSER_BACKEND` picks the engine behind the same governed runtime;
leases, allowlist, SSRF checks, approvals, challenge stops and budgets apply to
all four.

| Backend | Needs | JavaScript | Screenshot / PDF | Notes |
|---|---|---|---|---|
| `chromium` (default) | `weblens[browser]` + Chromium | Yes | Yes | Launches isolated headless Chromium through the loopback egress proxy and adblock. |
| `native` | Nothing (stdlib + bundled lxml) | No | No | WebLens' own static engine: `httpx` fetch checked by `DestinationPolicy` on the initial URL and every redirect hop (max 5), adblock, challenge detection, and lxml text/links/tables/forms/metadata extraction. `click` on a link follows it from the in-memory history; `type`, `submit`, `select`, `check`, `evaluate` raise `browser_action_rejected`. `observe` carries `rendered=false` and warns `static_shell` when the page looks JavaScript-only. |
| `cdp` | Playwright package; a loopback Chrome/Chromium started with `--remote-debugging-port` | Yes | Yes | Attaches with `connect_over_cdp(browser_cdp_url)` instead of launching. The URL must be loopback (`127.0.0.1`, `localhost`, `[::1]`) with an explicit port and no credentials; `http://127.0.0.1:9222` or `ws://127.0.0.1:9222/devtools/browser/...`. A non-loopback or malformed endpoint is refused at construction and reported by `weblens doctor` (`cdp_endpoint_invalid`). WebLens does not ship a CDP/WebDriver server. |
| `devtools` | A local Chrome, Chromium or Edge binary (auto-discovered, or `WEBLENS_BROWSER_EXECUTABLE`); no Playwright or Node | Yes | Yes | WebLens' own live engine: launches the browser itself with a throwaway profile behind the loopback egress proxy, speaks the DevTools Protocol over a stdlib WebSocket (`browser/devtools.py`), and enforces the session allowlist, `DestinationPolicy`, adblock and challenge detection through CDP `Fetch` interception. `weblens doctor` reports `browser_executable` / `browser_executable_found`; a missing binary is issue `browser_executable_not_found`. |

Capabilities are declared per engine (`capabilities()` on the adapter, returned
by `browser_session_create` and `browser_readiness.engine`); a tool whose
capability is absent returns `status: "unsupported"` (screenshot/PDF) or a
typed rejection rather than crashing. The native engine is a static reader and
the devtools engine is WebLens' own client for a locally launched browser, not
a from-scratch JavaScript engine: WebLens does not parse or execute scripts
itself, build a renderer, or emulate browser APIs.

## Safety model

Twelve boundaries, all enforced inside `BrowserRuntime` (or the engine/proxy
where noted). A caller cannot disable any of them from a tool argument.

1. **Tenant** — a session belongs to the authenticated tenant. The tenant is
   read from the API key / MCP auth context, never from the request body.
2. **Lease** — every session hands out a 256-bit lease. Every call must present
   it. A leaked `session_id` alone is useless; `browser_session_list` never
   returns leases.
3. **Domain allowlist** — a session is pinned to the domains it was created
   with. `docs.example.com` matches `example.com`; `notexample.com` does not.
   An empty allowlist means *any public host*, never any host: the egress policy
   below still applies.
4. **Egress** — Chromium is pointed at the in-process `BrowserEgressProxy`, so
   every hostname is resolved and validated once by `DestinationPolicy` before a
   socket opens. Chromium never resolves a destination itself, which closes the
   DNS-rebinding gap. Alternative IPv4 spellings that the WHATWG parser accepts
   (`2130706433`, `0x7f000001`, `017700000001`, `127.1`) are normalised to
   dotted-quad before the IP rules run. `localhost.`, credentials in the URL and
   backslashes in the authority are refused. A navigation that *lands* on a host
   the caller never named — a redirect, or an adapter that reports a different
   document — is re-checked in the runtime and fails as `browser_domain_blocked`
   without consuming the step budget. Images, media, fonts and stylesheets are
   aborted; requests to known ad/tracker hosts are also aborted (see *Ad and
   tracker blocking* below); service workers and downloads are disabled;
   `ignore_https_errors` stays `false`; TLS is never intercepted.
5. **Budgets** — navigations, actions, typed bytes and page text are each
   capped. Typed bytes are measured in UTF-8 bytes, not characters, so
   multi-byte text cannot overflow a 4-byte-per-character budget. Exhaustion is
   a hard error, never a silent truncation.
6. **Approval** — every click, submit, and sensitive typing operation requires a
   one-use, expiring approval, whatever its label says. A field detected as
   secret (password, one-time code, token input, etc.) is automatically marked
   sensitive, gated and redacted even when the caller did not set
   `"sensitive": true`. A snapshot ref such as `e3` is resolved against the live
   document before classification, so a ref cannot smuggle a "Buy now" click
   past the mutation gate.
7. **Binding** — an approval binds tenant, session, lease, lease epoch, action
   hash, document/frame/node identity, origin, payload and verification hashes,
   and expiry. It is consumed atomically *before* dispatch, compared in constant
   time, and rejected after replay, rebinding, expiry, navigation, DOM drift,
   epoch change, recovery or close.
8. **Freshness** — a prepared action is bound to the document generation it was
   prepared against. Navigating away or replacing the element turns it into a
   `browser_stale_element` error rather than a click on the wrong page.
9. **Verification** — transport dispatch is never semantic success. A
   consequential action needs a deterministic URL/text/selector post-condition;
   an unobserved outcome is `unverified`. A challenge page is `blocked` and is
   not worked around.
10. **Redaction** — secret field values, cookies, local storage, response bodies
    and screenshots of sensitive pages are not exposed. URL query/fragment
    secrets are redacted at the observation, snapshot and journal-error
    boundaries; sensitive typing returns only `value_length`. Provider
    credentials never enter browser environments, observations, evidence, logs
    or generated HTML.
11. **Injection boundary** — page text and model output are data, never
    authority. Injection findings are advisory warnings and cannot grant
    approval or invoke tools.
12. **Dashboard and recovery** — the dashboard is loopback-oriented, separately
    enabled, mounted only when the agent flag, dashboard flag and an API-key
    registry all exist, and requires bearer/`X-API-Key` auth (or the cookie
    session created by the browser sign-in form) plus Host, Origin,
    `X-WebLens-CSRF` and JSON content-type gates on mutations. The MCP API-key
    middleware hands only `/browser` and `/browser/...` request shapes to that
    gate (no `..`, `.` segments or `//`), so the browser sign-in form is
    reachable while every other HTTP route still needs the MCP credential. The
    optional task
    journal stores only secret-free metadata; a restart fences prior leases and
    approvals and marks unfinished effects/jobs `uncertain`, never replaying
    them. If the journal is enabled but unwritable, dispatch is refused rather
    than run untracked.

The full adversarial suite and its findings are in
[BROWSER_SECURITY_AUDIT.md](BROWSER_SECURITY_AUDIT.md).

## Ad and tracker blocking

The opt-in browser includes a request-level ad/tracker content filter:

- **Enabled by default** while the browser is enabled
  (`WEBLENS_BROWSER_ADBLOCK_ENABLED=true`). It aborts subresource requests whose
  hostname matches a curated suffix list of well-known ad, analytics and
  tracker networks, including scripts, XHR/fetch, iframes and other resource
  types that the static-asset rule does not cover.
- **Custom entries** — `WEBLENS_BROWSER_ADBLOCK_EXTRA_DOMAINS` adds comma- or
  newline-separated hostnames/URLs to the built-in suffix list.
  `WEBLENS_BROWSER_ADBLOCK_ALLOW_DOMAINS` overrides both for specific hosts.
  Matching is on label boundaries: `notdoubleclick.net` is never matched by
  `doubleclick.net`.
- **Bundled snapshot** — the package ships a local point-in-time derivation of
  EasyList and EasyPrivacy (`src/weblens/data/adblock/`: 94,572 host rules plus
  a conservative cosmetic subset, attributed in `NOTICE.md` under
  CC-BY-SA-3.0-or-later / GPL-3.0-or-later). It is enabled by
  `WEBLENS_BROWSER_ADBLOCK_BUNDLED_LISTS=true` and can be turned off when only
  the curated list and local filter files are wanted. It is read from package
  data, never fetched at runtime. If the bundled data is missing or corrupt the
  loader degrades to the curated list instead of failing engine startup.
- **Local filter lists** — `WEBLENS_BROWSER_ADBLOCK_FILTER_LISTS` takes
  newline/semicolon/comma-separated paths to local Adblock Plus / uBlock Origin
  filter-list files (for example EasyList). Supported syntax includes `||host^`
  domain rules, path and generic URL patterns, `@@` exceptions, `$domain=`,
  third-party/first-party and resource-type options (including `~` exclusions),
  `/regex/` rules, `##` / `#@#` cosmetic rules with domain scoping,
  `$important`, uBlock Origin aliases (`$xhr`, `$frame`, `$doc`, `$all`),
  `$badfilter` (two-pass signature matching that works before or after the rule
  it disables, is option-order insensitive and preserves `@@` polarity), and
  the cosmetic switch exceptions `$generichide`/`$ghide`,
  `$elemhide`/`$ehide` and `$specifichide`/`$shide`, and `$genericblock`
  (a site-scoped `@@` exception that disables generic network and regex rules
  on matching pages — including hostname rules and the bundled host snapshot —
  while rules bound to the page with `$domain=`, configured block domains and
  exceptions stay active). A block rule carrying
  `$redirect=` or `$rewrite=` is enforced as a strict abort - the package ships
  no redirect stub resources - and a redirecting `@@` exception is skipped
  rather than turned into an allowlist entry. Lists are read from the local
  filesystem only; the browser never downloads a list. Unknown options,
  scriptlets and extended CSS are ignored conservatively so an unsupported
  rule cannot over-block. Rule counts, per-host rule lists and list
  sizes are bounded (including a 10,000-rule generic-network cap and the
  exception cap), lists are parsed one at a time, and generic network rules are
  indexed by a token prefix so a full list does not require a linear scan on
  every request; pathological regex
  shapes (nested or stacked unbounded quantifiers, quantified alternations or
  optional groups) are rejected so a list cannot stall the request handler;
  the first limits hit produce non-fatal warnings. Third-party/first-party
  classification uses a
  curated shared second-level registry list plus a ccTLD fallback heuristic —
  an approximation, not the full Public Suffix List. `blocks_host()` follows
  the same allow/exception/block precedence as `match_url()`. Host matching
  converts Unicode hostnames to IDNA ASCII in both directions (a rule for
  `xn--bcher-kva.example` blocks `bücher.example` and vice versa) and treats
  IPv4/IPv6 literals as exact hosts only, so a rule for `4` never blocks
  `1.2.3.4`. Filter-list files may start with a UTF-8 BOM; LF and CRLF input are
  both accepted.
- **Cosmetic hiding** — `WEBLENS_BROWSER_ADBLOCK_COSMETIC=true` injects a small
  init script with conservative built-in CSS (`.adsbygoogle`, `[data-ad-slot]`,
  common ad containers and known ad iframes) plus generic filter-list cosmetic
  rules. Domain-specific rules and exclusion-only (`~domain##selector`) rules
  are applied per site after navigation in a separate sheet; `#@#` exceptions
  for that site win with `display:revert!important`. Broad substring selectors
  are rejected to avoid hiding unrelated content. Delivery has a strict-CSP
  fallback: a normal `<style>` element first; when a page's
  Content-Security-Policy blocks it, a constructed stylesheet in
  `document.adoptedStyleSheets` (which also covers nodes added later); and, if
  that is unavailable, inline `display:none` on matching nodes with a
  MutationObserver. The fallback applies only the same CSS display rule; it
  fetches nothing, does not evaluate page content, and does not pierce shadow
  roots. Site switches are honoured per host: `@@||site^$generichide` (or
  `$ghide`) and `@@||site^$elemhide` (or `$ehide`) are passed to the generic
  init script as host/domain-scoped skip rules so the generic sheet is not
  applied on that site, while `@@||site^$specifichide` (or `$shide`) drops that
  site's domain-specific sheet and keeps generic selectors. `$elemhide`
  suppresses all cosmetic hiding for the site.
- **Context-level routing and popups** - the route handler is installed on the
  browser context, not just the first page, so frames and any popup or extra
  tab created by page script are subject to the same scheme, destination,
  allowlist, static-subresource and ad/tracker checks. A popup owned by the
  session is aborted and closed, so an unexpected window cannot continue
  browsing outside the observation boundary with the session's cookies.
- **Scope and limits** - this is a content filter, not an anti-bot or
  challenge-bypass feature. It does not solve CAPTCHAs or work around bot walls,
  does not disable the domain allowlist/egress policy, and cannot guarantee
  blocking every advert: first-party sponsored content, ad creatives served
  from a site's own host, networks not on any loaded list, ads inside shadow
  roots, and pages whose CSP defeats every cosmetic fallback can still pass
  through. Filter lists are local files only — a URL-shaped entry is reported
  as not found and is never fetched — and snapshots are point-in-time; refresh
  the local files to update them.
- **Live evidence** — `tests/test_browser_adblock_live.py` drives real headless
  Chromium against a local fixture origin and asserts blocked requests never
  reach the server, allowed scripts still run, generic/domain cosmetic selectors
  apply, and a site exception rescues only its site. A strict-CSP fixture
  verifies ads are still hidden and late-inserted ad nodes are covered through
  the constructed-stylesheet/inline fallback. It also checks that
  `$generichide` suppresses only the generic sheet, `$specifichide` drops only
  the site sheet, a CAPTCHA page is reported as a challenge and never bypassed,
  and an unexpected `window.open` popup is aborted at context routing and
  closed. The opt-in `examples/adblock_live_probe.py` visits public sites once
  and reports matched request counts, engine-aborted counts
  (`BrowserEngine.adblock_metrics()`), timings and challenge status with a
  best-effort vendor label.
- **Public-site probe** — two sanitized observations from
  `examples/adblock_live_probe.py` are recorded:
  - Bundled snapshot only (94,572 host rules, no external list): 12 public
    sites across US, UK, FR, DE, ES, IN, AU and QA news/community properties;
    10 loaded normally and 2 returned a challenge page, reported as
    `challenge_reported` with vendor labels `recaptcha` (reddit.com) and
    `cloudflare` (indeed.com) — never solved or bypassed. Across all 12 sites,
    81 requests matched the filter and 76 were aborted at the engine's route
    handler. Report: `weblens/benchmarks/results/adblock_live_probe.json`.
  - Worldwide run with seven local lists on 2026-12-25T20:29Z (EasyList,
    EasyPrivacy, PGL adservers, uBlock Origin filters/privacy/quickfixes/
    badware; 124,235 local rules loaded alongside the snapshot, no filter
    warnings — the former 3,000-rule generic-network cap warning is gone after
    raising the cap to 10,000 and adding the token-prefix index): 62 public
    homepages across the Americas, Europe, Africa, Asia, the Middle East and
    Oceania. 56 loaded with visible text (`ok`), 3 produced no visible text
    (`empty_page`: nytimes.com, espn.com, zeit.de), 1 was a challenge page
    (`challenge_reported`: pravda.com.ua title "Just a moment..." labelled
    `cloudflare`) — never solved or bypassed — and 2 failed before content
    (`nav_error`: baidu.com `ERR_CONNECTION_CLOSED`, sina.com.cn
    `ERR_TUNNEL_CONNECTION_FAILED`); 0 policy blocks. 6,551 requests were
    observed; 534 requests across 51 sites matched the filter, 2,691 requests
    reached the route filter and 479 were aborted there (the remaining matched
    requests are static subresources aborted earlier by the
    static-subresource boundary). `ok` means visible text was observed, not
    HTTP 2xx. Report:
    `weblens/benchmarks/results/adblock_live_probe_worldwide.json` (per-list
    sizes and SHA-256 digests, local paths withheld). A single run is an
    observation, not a deterministic test, and public sites change.
- **Metrics** — `BrowserEngine.adblock_metrics()` returns bounded counters for
  the process (`checked`, `blocked`, `sources` by rule kind, up to 500
  `blocked_hosts` and 100 `blocked_samples`). `blocked_samples` URLs pass
  through the same query-secret redaction as observations and evidence.
  `checked` only counts requests that reached the filter; images, media, fonts
  and stylesheets are aborted earlier by the static-subresource boundary.
- Images, media, fonts and stylesheets are aborted by the engine independently
  of this filter.

## Tools

Registered only when `browser_agent_enabled` is true, the server runs the
`full` profile (stateful MCP calls are allowed), and the runtime is available.
A default install keeps exactly its four read-only `core` tools.

### Sessions

| Tool | Purpose |
|---|---|
| `browser_session_create` | Open a background session. Returns `session_id`, `lease`, `epoch`. |
| `browser_session_list` | Live sessions, current URL, step usage, pending approval. |
| `browser_session_close` | Close and release the lease. |

### Act

| Tool | Purpose |
|---|---|
| `browser_navigate` | Go to a URL and return a semantic snapshot once the page settles. |
| `browser_observe` | Read the page without acting. `offset`/`limit` page the text; `text_offset`, `next_offset` and `text_truncated` say when more exists. |
| `browser_action_prepare` | Stage an action. Returns `prepared` or `waiting_approval`. |
| `browser_action_execute` | Dispatch a prepared action and verify it. |
| `browser_act` | One-call action: read-only kinds (`scroll`, `hover`, `wait`, `back`, `forward`, `reload`, `read`) execute immediately; sensitive, consequential or verified actions return `waiting_approval` with the same ticket as prepare. |
| `browser_find` | Search the current page for a phrase (`limit` 1–50): bounded text snippets plus matching element `ref`s. |
| `browser_wait` | Poll the current page until `text_contains`, `url_contains` or `selector_present` matches (0–30 s); returns `ok`, `timeout` or `blocked`. |
| `browser_extract` | Apply a declarative CSS extraction schema and return structured records (see below). |

`browser_act` accepts `check` and `evaluate` in addition to the kinds listed
above; both are approval-gated, and `evaluate` additionally requires
`WEBLENS_BROWSER_EVALUATE_ENABLED=true`.

After navigation the runtime runs a bounded settle probe: it waits for network
idle and then DOM stability, capped by `WEBLENS_BROWSER_SETTLE_TIMEOUT_S`
(default `2.5` s; `0` returns as soon as DOMContentLoaded fires). Endless
beacons or animations cannot stall a run.

### Document views and rendering

Read-only helpers over the current page. Each returns `status: "blocked"` with
empty data on a challenge page and re-checks the session allowlist. HTML is
parsed with lxml, so Chromium, CDP and the native engine produce the same
artefact shape.

| Tool | Returns |
|---|---|
| `browser_html` | Bounded page HTML source (`max_chars` 200-200,000); with `selector`, only the outer HTML of the first CSS match. |
| `browser_links` | http(s) links with text, resolved href, rel and internal/external flag (`limit` 1-500), de-duplicated by URL; `selector` scopes the search. |
| `browser_markdown` | Deterministic Markdown for the page or a CSS subtree (`selector`, `main_only`, `links`/`images` toggles, `max_chars` 100-200,000). Hidden nodes are skipped; relative links/images resolve against the page URL and non-http(s) targets are dropped. |
| `browser_metadata` | Title, description, canonical URL, favicon/icons, feeds, author, published/modified dates, language, robots, OpenGraph/Twitter tags, alternates, JSON-LD, schema.org microdata, headings and element counts. |
| `browser_tables` | Every non-layout HTML table as headers plus rows of text cells (`max_tables`, `max_rows`); `colspan` pads with empty cells and `rowspan` repeats the cell value; `format="csv"` adds CSV text (`csv`, `csv_truncated`); `selector` scopes extraction. |
| `browser_forms` | Each form's action, method and fields with name, type, label and options. Field values are never returned; secret fields are flagged. |
| `browser_tree` | Document outline: heading hierarchy, landmarks and structural counts. |
| `browser_structured_data` | Parsed JSON-LD (`application/ld+json`) blocks, including `@graph` items. |
| `browser_cookies` | Cookies visible to this session's isolated context: name, domain, path and flags. Values are always redacted. |
| `browser_screenshot` | PNG of the current viewport as `image_base64` with byte count and sha256. Refused on pages with secret fields or a pending sensitive approval; `unsupported` on engines without a renderer. |
| `browser_pdf` | PDF of the document as `pdf_base64` with byte count and sha256. Same refusal rule; `unsupported` without a renderer. |
| `browser_evaluate` | Evaluate a JavaScript expression (<= 4,000 chars). Disabled unless `WEBLENS_BROWSER_EVALUATE_ENABLED=true`; returns `waiting_approval` like a click and executes only through `browser_action_execute` with the ticket. The bounded JSON result appears as `eval_result` (`{"expression": ..., "value": ...}`). |

### Structured extraction

`browser_extract` (and `BrowserRuntime.extract` / `extract_from_html` in
`browser/extract.py`) reads records from the rendered DOM with a small,
deterministic schema:

```jsonc
{
  "container": "article.product",   // optional CSS selector; default is the page body
  "multiple": true,                 // one record per container match (default auto)
  "limit": 50,                      // optional record cap (1-200)
  "fields": [
    {"name": "title", "selector": "h1"},
    {"name": "price", "selector": ".price", "type": "number"},
    {"name": "href", "selector": "a.buy", "attr": "href", "absolute": true},
    {"name": "sku", "selector": ".sku", "regex": "SKU:\\s*([A-Z0-9-]+)", "group": 1}
  ]
}
```

Field options: `selector` (relative to the container; omit it to read the
container itself), `attr` with `absolute: true` to resolve links against the
page URL, `all` (alias `list`) to return every match, `type` (`text`, `html`,
`outer_html`, `markdown`, `number`), `regex`/`group`, `replace`, and `limit`.
With `regex` and a string `replace`, every match is substituted (supporting
`$1`-style capture references) before an optional numeric conversion; without
a string `replace`, the first match (or `group`) is taken. `type: "markdown"`
uses the same renderer as `browser_markdown`.

`fields` may also be a name-to-spec mapping, and a field may carry nested
`fields` to return a record, or an array of records with `all: true` (its
`selector` then picks the repeated item):

```jsonc
{
  "container": "main",
  "title": "h1",
  "products": {
    "selector": ".product",
    "all": true,
    "fields": {
      "name": "h2",
      "url": {"selector": "a", "attr": "href", "absolute": true},
      "price": {"selector": ".price", "regex": "[^0-9.]+", "replace": "", "type": "number"}
    }
  }
}
```

The schema is validated before the page is touched; malformed selectors or
regexes fail with `browser_action_rejected`. Extraction is read-only and runs
the same landing (allowlist) and challenge checks as `browser_observe`: a
challenge page returns `status: "blocked"` without evaluating the schema,
secret fields come back as `[REDACTED]`, and output is bounded (max 40 fields
per level, 24 nesting levels, 100,000 field/match visits, 200 records, 20,000
characters per value). It never fetches, executes script or follows links.

### Scraping behaviour and limits

The Markdown, table, metadata and link views are deterministic lxml-based
conversions of whatever HTML the active engine returns. `chromium`, `cdp` and
`devtools` return the rendered DOM; `native` returns the server HTML and warns
via the normal `static_shell` observation route, so script-built content is
absent there. These helpers are best-effort structural extraction, not a
layout engine:

- hidden-node detection covers `hidden`, `aria-hidden="true"` and inline
  `display:none`/`visibility:hidden`; stylesheet- or script-applied hiding is
  not evaluated statically;
- `main_only` is a prose-weight/link-density heuristic and can pick the wrong
  block; pass `selector` when the site's structure is known;
- no shadow DOM traversal, and iframes are skipped;
- CSV cells are written verbatim apart from RFC-style quoting; formulas
  (`=`, `+`, `-`, `@`) are not neutralised, so treat exported cells as
  untrusted data;
- a page that is a bot challenge stays `blocked`; nothing here solves or
  bypasses it.

### Whole tasks in the background

| Tool | Purpose |
|---|---|
| `browser_goal_run` | Submit an ordered step plan, get a `job_id` back immediately. |
| `browser_goal_status` | Poll the job: per-step dispatch and verification. |
| `browser_goal_list` | This tenant's jobs, newest first. |
| `browser_goal_cancel` | Cancel a job and close its session. |

`browser_goal_run` never self-approves. A step that needs approval pauses the
job with status `awaiting_approval`, `dispatched: false`, and returns the
approval ticket (`action_hash`, `approval_id`, `expiry`) for a human to decide.

### One-call agent goal

| Tool | Purpose |
|---|---|
| `browser_agent_run` | Run a bounded goal → plan → act loop with the model configured by `WEBLENS_LLM_*` and return the loop summary (including the model's `answer` when it replied done) in one call. |

It creates a session when none is given (`allowed_domains`, optional start
`url`), delegates to `run_decision_loop` and reports `not_configured` without
creating a session when neither `WEBLENS_LLM_BASE_URL` nor `WEBLENS_LLM_MODEL`
is set. `awaiting_approval` returns the ticket and leaves the session open so
`browser_action_execute` can finish it; `blocked` stops on a challenge without
invoking the model further. The tool is registered under the same three gates
as every browser tool (flag on, `full` profile, stateful allowed) and does not
depend on `WEBLENS_BROWSER_BACKGROUND_JOBS`.

### Manual takeover (handoff)

| Tool | Purpose |
|---|---|
| `browser_handoff_begin` | Pause the agent and hand the page to a human operator holding the same lease. |
| `browser_handoff_end` | Resume the agent and invalidate prepared actions from before the takeover. |

A handoff auto-expires after `WEBLENS_BROWSER_HANDOFF_TTL_S` (default 300s) so a
forgotten takeover cannot freeze a session forever. While active, agent
navigation, preparation and dispatch are refused. The browser stays headless
unless `WEBLENS_BROWSER_VISIBLE=true`; `reveal` reports whether a window was
actually surfaced. A challenge or sensitive confirmation is done by the human
directly — the runtime never solves it.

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
challenge page loads, `"semantic_status": "blocked"`; the evidence list keeps
`challenge=detected` and adds `challenge_vendor=<label>` when the page matches a
known challenge vendor (`recaptcha`, `hcaptcha`, `arkose`, `datadome`,
`perimeterx`, `akamai`, `aws-waf`, `imperva`, `kasada`, `cloudflare`,
`geetest`, `tencent-captcha`, `aliyun-captcha`, `yandex-smartcaptcha`,
`friendlycaptcha`, `altcha`, `mcaptcha`, `queue-it`, `ddos-guard`, `sucuri`,
`vercel`, `wordfence`, `radware`, `variti`, `qrator`, `stormwall`, or
`generic`). Detection is heuristic and only labels a page that already tripped
the challenge detector; it is not proof of the underlying product. Strong
markers such as `verify you are human` or `Just a moment...` match anywhere;
localised prompt phrases (French, German, Spanish, Portuguese, Italian, Dutch,
Polish, Russian/Ukrainian, Japanese, Chinese, Korean, Arabic, Turkish,
Indonesian, Hindi, Vietnamese, Thai, Nordic/Central European, Greek and Hebrew)
and localised "one moment" titles are also recognised, but those phrases only
count on the page title or on a short page (3,000 characters or fewer), so a
long article quoting them is not flagged. The bare word `captcha` in page text
only counts on a short page with instruction-like wording, so a long article
about CAPTCHA or a login form that merely mentions it is not reported as a bot
wall. No challenge is ever solved, bypassed or retried to evade the wall.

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
| `awaiting_approval` | A step needs human approval; the job paused before dispatch. |
| `awaiting_human` | The operator took the page over manually; the job paused without closing the session. |
| `blocked` | A bot wall stopped the run. |
| `failed` | A step raised; the job stopped there. |
| `cancelled` | Cancelled by the caller, or the session died mid-run. |

Mark a step `"description": "optional: …"` to let the run continue past its
verification miss.

## Watching it

With `WEBLENS_BROWSER_DASHBOARD_ENABLED=true`:

- `GET /browser` — a live view: session list, approvals panel, current URL, page
  text, challenge badge (with a best-effort vendor label when one was
  classified) and a live **AI activity** timeline that shows each step as it
  happens: session open/close, navigate, read (characters, paragraph count and a
  redacted excerpt), scroll (`scroll down 800 px` / `scroll up ...`), type
  (`typed "…"` for non-sensitive input only), click/submit/press/select/wait
  with their target, best-effort intent tags (`email`, `application`,
  `sign-in`, `purchase`) when the target label says so, prepared actions,
  approval requests, executed actions and their status, handoffs, challenge
  detections and adblock counters. The panel polls
  `GET /browser/api/activity?since=<cursor>` every 1.5s, has **live: on/off**,
  per-category filter chips (navigate, read, scroll, actions, email, approvals,
  alerts), a text search box, and click-to-expand excerpts. The page-text panel
  has a **screenshot** button for the selected session (lease required) that
  renders the PNG through a `data:` URL. On narrow windows (≤1100px) the
  activity feed moves to the top and empty states explain how to start a
  session. Opened in a browser without a key, it serves a static sign-in form;
  `POST /browser/api/login` exchanges the API key for an opaque, HttpOnly,
  SameSite=Strict cookie held in process memory, and `POST /browser/api/logout`
  revokes it. The key is never stored in the page or placed in a URL.
- `GET /browser/api/sessions`
- `GET /browser/api/activity?since=<cursor>&limit=<n>` — tenant-scoped copy of
  the bounded in-memory activity ring (`WEBLENS_BROWSER_ACTIVITY_MAX_EVENTS`,
  default 200, clamped 20–2000) plus the adapter's adblock counters. Excerpts
  are capped by `WEBLENS_BROWSER_ACTIVITY_EXCERPT_CHARS` (default 400, clamped
  80–2000); URLs are redacted, control characters stripped, sensitive typed
  values are never recorded, and a malformed field can never fail an operation.
  Nothing is persisted to disk.
- `POST /browser/api/observe`
- `GET /browser/api/approvals`
- `POST /browser/api/execute` — execute an already prepared action.
- `POST /browser/api/screenshot` — PNG (JSON body), when the adapter renders one.
  Refused while secret fields exist or a sensitive action is pending.

Every mutating dashboard call needs three things: a valid API key, a
`X-WebLens-CSRF` header, and a same-origin `Origin`. The `Host` header is
checked against `WEBLENS_ALLOWED_HOSTS`, which closes the DNS-rebinding path into
a loopback listener.

The MCP HTTP auth middleware lets `/browser` and its subpaths reach that
dashboard gate (refusing `..`, `.` segments and `//` shapes), so a browser
without an API-key header can load the sign-in form; every other HTTP route
still needs the MCP credential.

The dashboard can watch and approve. It cannot prepare an arbitrary action or run
free-form page JavaScript.

**Loopback desktop companion.** `weblens tray` (and only it, on a loopback bind)
sets `WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS`. A browser navigation cannot attach
an API-key header, so on loopback the dashboard admits a same-origin browser
navigation as the shared `default` tenant — the same identity a loopback MCP
client already gets — and the tray click lands on the live feed instead of a
sign-in form. The guard stays strict: the Host allowlist must pass, a
cross-origin `Origin` or `Sec-Fetch-Site: cross-site` is refused, and every
mutating route still requires the `X-WebLens-CSRF` header plus a same-origin
`Origin`. Enabling the flag on a non-loopback bind is refused (exit 2), and any
configured API key remains the MCP bearer token.

### System-tray icon (Windows, optional)

`weblens tray` starts the same server as `weblens serve --http --tray` and sets
the browser agent, dashboard, full profile and one-time key defaults in memory.
`weblens serve --http --tray` is the explicit form: it requires `--http`
(running `weblens serve --tray` without `--http` exits 2), the browser and
dashboard flags, and an API key; if a precondition is missing it exits 2 naming
what is missing and pointing at `weblens tray`.

- **Left click** or **Open WebLens live activity** opens
  `http://127.0.0.1:<port>/browser` in a chromeless Edge/Chrome `--app=` window
  when one is installed (falling back to the default browser). A bind address of
  `0.0.0.0` / `::` is normalised to loopback for the link.
- **Copy dashboard link** copies the local URL to the clipboard. The tray only
  ever holds the loopback URL — never an API key or session lease — and
  **Quit WebLens tray** stops the server that launched the icon.
- The icon is drawn at runtime as an accent-blue lens (with the generic
  application icon as fallback), its tooltip reads
  `WebLens — click to watch the AI browse`, and a one-time startup balloon
  points at the Windows 11 notification-area overflow: **click `^` near the
  clock**, then the icon (drag it onto the taskbar to pin it). New tray icons
  start inside that overflow by default. The icon re-registers itself if
  Explorer restarts (`TaskbarCreated`).
- The tray is pure standard library (`ctypes`, `weblens/tray.py`), strictly
  opt-in, and only supported on Windows; on other platforms `--tray` prints a
  clear message and the server runs normally.
- It needs an interactive desktop session. If the Windows shell refuses
  `Shell_NotifyIconW` (for example error 5, access denied, in a sandboxed or
  lower-integrity process), the Win32 error is reported on stderr and the HTTP
  server keeps running without an icon. Icon registration cannot be verified
  from a low-integrity automated shell; the tray tests cover the Win32 call
  sequence with fakes.

## Skills and MCP prompts (for local LLMs)

Every skill is a short, tool-accurate playbook: when to use it, the tools in
order, how to verify, and the guardrails that never bend (untrusted page text,
no CAPTCHA solving, no credentials typed by the model, approval for every click
and submit, honest `semantic_status`). The catalog (19 skills: 15 browser, 4
research) lives in `src/weblens/skills.py` and is surfaced three ways:

1. **MCP prompts** — `prompts/list` / `prompts/get` on any MCP client. Browser
   skills are listed only when the browser surface actually exists
   (`--profile full`, `WEBLENS_BROWSER_AGENT_ENABLED=true`, stateful tools
   allowed), so a client is never offered a workflow whose tools are absent.
   Research skills, including `local_llm_quickstart`, are available in every
   profile.
2. **CLI** — for local models that do not speak MCP prompts:

   ```bash
   weblens skills                              # name, category, one-line description
   weblens skills --category browser           # only browser playbooks
   weblens skills browser_scroll_long_page     # full plain-text playbook
   weblens skills --json  /  weblens skills <name> --json [--pretty]
   ```

3. **Server instructions** — the MCP `initialize` instructions name the skills
   and the browser workflow order.

| Skill | Category | What it teaches |
|---|---|---|
| `local_llm_quickstart` | research | Start `weblens tray` or `serve`, discover tools/skills, run a first grounded task from Ollama, LM Studio, llama.cpp or any OpenAI-compatible/MCP client. |
| `web_research` | research | Search → extract verbatim spans → synthesize with citations. |
| `source_comparison` | research | Compare sources and report agreement, conflict and gaps. |
| `site_crawl_and_answer` | research | Map/crawl a docs site, index with Crawl2RAG, answer grounded. |
| `browser_browse_and_read` | browser | Create a session, navigate, read, follow changes, close. |
| `browser_scroll_long_page` | browser | Scroll in 800px steps (negative = up), re-observe, stop when nothing new appears. |
| `browser_follow_link` | browser | Click links and use back/forward/reload inside the allowlist. |
| `browser_fill_form` | browser | Type/select/press/submit with verification predicates and approval gates. |
| `browser_apply_to_job` | browser | Multi-step job application; `application` intent tag; human handoff for accounts. |
| `browser_email_triage` | browser | Read/search/summarize webmail; human signs in via handoff; `email` intent tag. |
| `browser_email_reply` | browser | Compose a reply, prepare Send as approval-gated, verify "Message sent". |
| `browser_login_handoff` | browser | Pause for login / 2FA / CAPTCHA with `browser_handoff_begin`/`_end`. |
| `browser_handle_challenge` | browser | Recognise challenge flags/vendors, report `blocked`, never bypass. |
| `browser_checkout` | browser | Cart and checkout steps; read totals; stop before payment until confirmed. |
| `browser_background_goal` | browser | Submit an ordered step plan, poll status, cancel, resume approvals. |
| `browser_agent_goal` | browser | Hand a whole goal to `browser_agent_run` / `weblens agent` with `WEBLENS_LLM_*`; review tickets, handoff on login, stop at challenges. |
| `browser_supervised_operator` | browser | Use the tray/dashboard live activity feed and approvals panel. |
| `browser_extract_structured_data` | browser | Read a rendered table, list or card set into records with `browser_extract` (declarative CSS schema), without inventing missing cells. |
| `browser_compare_pages` | browser | Multiple sessions side by side, scrolling tables, quoting claims. |

Local-LLM wiring and copy-paste prompt patterns are in
[docs/SKILLS.md](SKILLS.md) and [examples/clients/](../examples/clients/README.md).

## Crash recovery journal

Set `WEBLENS_BROWSER_JOURNAL_ENABLED=true` to persist metadata about in-flight
effects and background jobs (default off; empty `WEBLENS_BROWSER_JOURNAL_PATH`
means `<cache_dir>/browser_journal.jsonl`). The journal is secret-free: it never
stores leases, approval ids, typed values, verification predicates, cookies or
page text, and URLs are redacted before they are written. A sensitive action's
hash is omitted because it is derived from the secret value.

- An effect is journaled as `intent` before dispatch, then `dispatched` and a
  terminal outcome (`ok`, `unverified`, `blocked`, `failed`). `uncertain` is
  deliberately **not** terminal: it marks an ambiguous mid/post-dispatch failure
  or cancellation and stays open for recovery.
- Local pre-dispatch validation errors (`BrowserStaleElement`,
  `BrowserActionRejected`, `ValueError`, `TypeError`, …) are journaled as
  `failed, dispatched=false` and do not count as uncertain effects. Only
  ambiguous mid/post-dispatch failures or cancellation become
  `uncertain, dispatched=true`.
- If the journal is enabled but cannot be written before dispatch, the action is
  refused rather than executed untracked. An unreadable journal path fails at
  runtime construction; `recovery_report` then exposes `journal_enabled: true`
  and a non-empty `journal_error` instead of silently disabling recovery.
- On the next start, any effect or job left in flight is marked `uncertain` and
  reported by `BrowserRuntime.recovery_report(tenant)`. There is **no automatic
  replay**: a new semantic decision is required.
- Every restart fences all prior sessions/leases and invalidates all approvals,
  because neither is persisted.
- Retention is bounded (`WEBLENS_BROWSER_JOURNAL_MAX_ENTRIES`, default 500) with
  atomic compaction; a torn final JSONL line is tolerated.

## Provider-neutral decision loop

`weblens.browser.decision.run_decision_loop(runtime, tenant, session_id, lease,
goal, provider)` is a bounded loop that lets a provider propose steps while the
runtime remains the only authority. It is exposed as the Python API below, as
the `weblens agent` CLI command and as the MCP `browser_agent_run` tool (both
in `browser/agent.py`, which builds the provider from `WEBLENS_LLM_*`, creates
or reuses a session, navigates to an optional start URL and closes the provider
it owns):

```python
from weblens.browser.decision import CallableProvider, Decision, run_decision_loop

async def propose(ctx):
    # inspect ctx.observation (already redacted and injection-labelled)
    return Decision(url="https://example.com/login", text_contains="Sign in")

result = await run_decision_loop(runtime, tenant, sid, lease, "log in", CallableProvider(propose))
```

`DecisionProvider` is a one-method protocol (`async decide(context)`), so an HTTP
LLM, a local model or a deterministic script can implement it. Provider
credentials belong to the provider and are never passed to the browser, its
observations, evidence or logs. The loop:

- stops with `awaiting_approval` and a ticket when a click, submit or sensitive
  type needs approval — it never approves its own proposal and does not dispatch;
- stops with `blocked` on a challenge and `partial` on an unobserved predicate
  (unless the decision description begins with `optional:`);
- refuses to start with `needs_review` when the task journal reports an
  uncertain effect or interrupted job for the tenant, until the caller reviews
  it and passes `review_acknowledged=True`;
- is capped by `max_decisions` (`budget_exhausted`) and respects
  `browser_max_steps`; if a weak model proposes the same step four times in a
  row it stops with `stalled` instead of spending the remaining budget on a
  loop;
- records a `done` reply's optional `answer` on the summary (`answer` is `""`
  when the provider gave none), so a goal such as "what is the price?" returns
  the model's answer alongside the step evidence instead of only a status;
- fails closed on an unknown action kind and names the allowed kinds, and
  reports a provider failure with the adapter's bounded fixed reason
  (`ProviderReplyError`) while any other exception keeps only its type name;
- closes the session on normal completion only when `close_on_finish=True`;
  paused, human-held, uncertain or handoff sessions stay open.

### Built-in OpenAI-compatible provider

`weblens.browser.providers.OpenAICompatibleProvider` adapts any
`/chat/completions`-shaped endpoint (OpenAI-compatible hosted APIs, vLLM, LM
Studio, llama.cpp server, Ollama's OpenAI compatibility layer):

```python
from weblens.browser.providers import OpenAICompatibleProvider

provider = OpenAICompatibleProvider(
    base_url="http://127.0.0.1:11434/v1",  # local Ollama: no key needed
    model="qwen2.5:7b",
    max_retries=2,
)
result = await run_decision_loop(runtime, tenant, sid, lease, "find the price", provider)
await provider.aclose()

# or configure from the environment:
provider = OpenAICompatibleProvider.from_env("WEBLENS_LLM_")
# WEBLENS_LLM_BASE_URL, WEBLENS_LLM_MODEL, WEBLENS_LLM_API_KEY,
# WEBLENS_LLM_TIMEOUT_S, WEBLENS_LLM_PROMPT_FORMAT,
# WEBLENS_LLM_PROVIDER, WEBLENS_LLM_API_VERSION
```

#### Provider wire formats

Despite the class name, the adapter speaks six request/response shapes. Set
`WEBLENS_LLM_PROVIDER` (or `wire_format=` / `provider=` in Python) to choose;
every wire produces the same decision JSON contract, so the loop, parsing,
governance and retry rules are shared.

| `WEBLENS_LLM_PROVIDER` | Wire | Default endpoint | Auth | Notes |
|---|---|---|---|---|
| `openai` (default), `openrouter`, `groq`, `mistral`, `local`, `vllm`, `lmstudio`, `llamacpp`, `openai-compatible` | OpenAI chat completions | preset URL or `WEBLENS_LLM_BASE_URL` | `Authorization: Bearer` | `max_tokens`, `temperature`, `stream: false`. |
| `ollama` | `/api/chat` | `http://127.0.0.1:11434` | optional | `options.num_predict` / `options.temperature`; `stream: false`. |
| `anthropic` / `claude` | Messages API | `https://api.anthropic.com/v1/messages` | `x-api-key` + `anthropic-version` | System prompt sent separately; assistant/user roles preserved. |
| `gemini` / `google` | `generateContent` | `https://generativelanguage.googleapis.com/v1beta/models/<model>:generateContent` | `x-goog-api-key` | `systemInstruction`, `generationConfig.maxOutputTokens`; `promptFeedback.blockReason` surfaces as a `ProviderError`. |
| `azure` / `azure-openai` | Azure OpenAI chat completions | `<base>/openai/deployments/<model>/chat/completions?api-version=...` | `api-key` | `model` is the deployment name; `WEBLENS_LLM_API_VERSION` defaults to `2024-06-01`. |
| `cohere` | Cohere v2 chat | `https://api.cohere.com/v2/chat` | `Authorization: Bearer` | Reads `message.content` (string or text parts). |

An unknown provider/wire is rejected with `ValueError`. `weblens doctor`'s
`llm` block reports `provider` and `wire_format` with the other credential-free
fields. Ollama is the only local wire that expects no compatibility layer; any
other local server that implements `/chat/completions` uses `openai`.

Contract details:

- `prompt_format` defaults to `"text"`: the same bounded, redacted fields are
  rendered as compact readable lines (goal, step, url, title, text, an
  `ref | role | name | href` element list, history, last result) because small
  local models follow that contract more reliably than a large JSON blob.
  `"json"` (also via `WEBLENS_LLM_PROMPT_FORMAT=json`) keeps the machine
  contract; `build_decision_messages(..., prompt_format=...)` accepts only
  `text` or `json`.
- Model output must be one JSON object; a single ```json fence, or one
  decision-shaped object embedded in short prose (for example `Here is my
  step: {...}`) is accepted, while ambiguous multi-fence output and objects
  with no recognised decision key are rejected. Malformed output raises
  `ProviderReplyError` (a `ProviderError` with a fixed, caller-safe message)
  and is never retried, so a parse failure cannot become a duplicated browser
  effect; the decision loop surfaces that reason in its `error` field.
- A `{"done": true, "answer": ...}` reply ends the loop; the answer (also
  accepted under `"value"`, capped at 2,000 characters) is exposed as
  `answer` on the loop summary, `browser_agent_run` result and `weblens agent`
  output. Numeric answers such as `{"done": true, "answer": 45}` are accepted
  and stringified for weak models that omit the quotes; booleans and
  collections are ignored. `parse_final_answer` returns `""` for anything that
  is not a valid `done` reply and never raises.
- Only known decision fields are copied out; extra keys such as `"approved":
  true` or `"lease"` are ignored, and known fields are strictly type-checked
  (`"allow_mutation": "false"` is rejected rather than treated as truthy).
- Only transport failures, timeouts, 408/409/425/429 and 5xx are retried, with
  bounded exponential backoff (`max_retries`, default 2). 4xx authorization
  errors fail immediately.
- The prompt contains only the goal, step number, runtime-redacted observation
  (bounded text/elements), trimmed step history and last result — never leases,
  session ids, typed secrets or the API key.
- The API key is sent only in the `Authorization` header (or taken from custom
  headers), is hidden from `repr`, excluded from every error message, and is
  never placed in the browser environment. `base_url` with embedded credentials
  is rejected.
- The adapter owns its `httpx.AsyncClient` unless one is injected; call
  `aclose()` (or use `async with`). An injectable `httpx` transport makes it
  testable without a network.

`weblens agent "<goal>" --url <start>` and the MCP `browser_agent_run` tool use
this provider from `WEBLENS_LLM_*` in the process environment (not `.env`),
return the model's `answer` when it replied done, and default to the text
prompt format (set `WEBLENS_LLM_PROMPT_FORMAT=json` for the JSON observation).
On an interactive terminal `weblens agent` also asks before dispatching an
approval-gated action and then resumes the same session (see the CLI section
above).
See `examples/provider_openai.py` for the raw Python API version; local-model
support requires only an OpenAI-compatible endpoint (no model-specific code).

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `WEBLENS_BROWSER_AGENT_ENABLED` | `false` | Master switch. Off means no browser tools at all. |
| `WEBLENS_BROWSER_DASHBOARD_ENABLED` | `false` | Serve `/browser`. Requires the agent switch. |
| `WEBLENS_BROWSER_DASHBOARD_LOCAL_ACCESS` | `false` | Loopback-only key-less dashboard for `weblens tray` (admits same-origin navigations as the `default` tenant; refused on a non-loopback bind). |
| `WEBLENS_BROWSER_ACTIVITY_MAX_EVENTS` | `200` | Bounded in-memory activity ring for the dashboard live panel (20–2000). |
| `WEBLENS_BROWSER_ACTIVITY_EXCERPT_CHARS` | `400` | Characters of each page/action excerpt kept in an activity entry (80–2000). |
| `WEBLENS_BROWSER_MAX_SESSIONS_PER_TENANT` | `4` | Concurrent sessions per tenant. |
| `WEBLENS_BROWSER_SESSION_IDLE_S` | `600` | Idle seconds before a session is reclaimed. |
| `WEBLENS_BROWSER_ACTION_TTL_S` | `60` | Approval lifetime. |
| `WEBLENS_BROWSER_MAX_STEPS` | `40` | Navigations per session, and steps per goal. |
| `WEBLENS_BROWSER_MAX_TYPED_BYTES` | `4096` | Total typed bytes per session. |
| `WEBLENS_BROWSER_MAX_TEXT_CHARS` | `8000` | Page text returned per observation. |
| `WEBLENS_BROWSER_TIMEOUT_S` | `20` | Per-action browser timeout. |
| `WEBLENS_BROWSER_BACKEND` | `chromium` | Engine behind governed sessions: `chromium` (Playwright launch), `native` (static, no JS/Playwright), `cdp` (attach to a loopback Chrome debugging port) or `devtools` (WebLens' own live engine: launches a local Chrome/Chromium/Edge over a stdlib DevTools WebSocket, no Playwright/Node). |
| `WEBLENS_BROWSER_CDP_URL` | empty | Loopback CDP endpoint for `browser_backend=cdp` (for example `http://127.0.0.1:9222`). Non-loopback, credential-bearing or port-less values are refused. |
| `WEBLENS_BROWSER_EXECUTABLE` | empty | Chrome/Chromium/Edge binary for `browser_backend=devtools`. Empty auto-discovers a Playwright-downloaded Chromium build, then system Chrome/Chromium/Edge. |
| `WEBLENS_BROWSER_EVALUATE_ENABLED` | `false` | Allow page-context JavaScript (`kind="evaluate"` / `browser_evaluate` / `weblens page --eval`). Also approval-gated; requires a JS-capable engine. |
| `WEBLENS_BROWSER_SETTLE_TIMEOUT_S` | `2.5` | Cap for the post-navigation settle probe (network idle, then DOM stability; 0–15). `0` disables the probe. |
| `WEBLENS_BROWSER_VERIFY_TIMEOUT_S` | `1.0` | Bounded poll for a post-condition after dispatch. |
| `WEBLENS_BROWSER_BACKGROUND_JOBS` | `true` | Expose `browser_goal_*` with the browser surface; `false` omits those four tools. |
| `WEBLENS_BROWSER_VISIBLE` | `false` | Launch a visible window for manual takeover; the default is headless. |
| `WEBLENS_BROWSER_HANDOFF_ENABLED` | `true` | Allow explicit manual takeover by the lease holder. |
| `WEBLENS_BROWSER_HANDOFF_TTL_S` | `300` | Takeover auto-expiry. |
| `WEBLENS_BROWSER_JOURNAL_ENABLED` | `false` | Write secret-free crash/restart recovery metadata. |
| `WEBLENS_BROWSER_JOURNAL_PATH` | `<cache_dir>/browser_journal.jsonl` | Journal location when enabled. |
| `WEBLENS_BROWSER_JOURNAL_MAX_ENTRIES` | `500` | Retention cap for resolved entries. |
| `WEBLENS_BROWSER_ADBLOCK_ENABLED` | `true` | Abort requests to known ad/tracker hosts (content filter, not CAPTCHA bypass). |
| `WEBLENS_BROWSER_ADBLOCK_COSMETIC` | `true` | Inject conservative CSS to hide common ad containers. |
| `WEBLENS_BROWSER_ADBLOCK_BUNDLED_LISTS` | `true` | Load the bundled EasyList/EasyPrivacy-derived snapshot (local package data). |
| `WEBLENS_BROWSER_ADBLOCK_EXTRA_DOMAINS` | empty | Extra blocked host suffixes (comma/whitespace separated). |
| `WEBLENS_BROWSER_ADBLOCK_ALLOW_DOMAINS` | empty | Host suffixes exempt from the filter. |
| `WEBLENS_BROWSER_ADBLOCK_FILTER_LISTS` | empty | Local EasyList/uBO-style filter-list paths (newline/semicolon/comma separated; disk only, bounded). |
| `WEBLENS_BROWSER_TEMP_DIR` | empty (system temp) | Writable directory for throwaway Chromium profiles; set when a sandbox denies `mkdtemp`. |

## Operator checks

- `weblens doctor` prints a `browser_agent` block (`enabled`, `dashboard_enabled`,
  `playwright_installed`, `chromium_available`, `backend`, `engine_ready`,
  `handoff_enabled`) plus `browser_readiness`: status (`disabled` / `ready` /
  `degraded`), issues and hints, an `engine` block (`backend`,
  `cdp_url_configured`, `cdp_url_valid`, `cdp_error`, `browser_executable`,
  `browser_executable_found`, `evaluate_enabled`, `needs_playwright`,
  `needs_chromium`), Playwright version, Chromium search
  roots/`PLAYWRIGHT_BROWSERS_PATH`, journal path writability, temp dir
  writability, dashboard mountability (agent flag + dashboard flag + API key
  registry) and handoff/visible/background-job flags. `engine_ready` is
  always true for `native`, requires Playwright plus a valid loopback URL for
  `cdp`, a local Chrome/Chromium/Edge binary for `devtools`, and Playwright plus
  Chromium for `chromium`. The readiness probe
  creates no directories and launches no browser; it only writes and removes a
  zero-byte probe file in configured directories when the browser is enabled.
  It never touches the network without `--live`.
- `weblens doctor` also prints an `llm` block (`configured`, credential-free
  `base_url`, `model`, `api_key_set`, `prompt_format`, `provider`,
  `wire_format`, plus a setup hint when unconfigured), the router's
  provider-cooldown snapshot and the HTTP auth/rate-limit summary. URL userinfo,
  queries and fragments are stripped so a token pasted into a URL never appears
  in diagnostics.
- `GET /healthz` is liveness; `GET /readyz` returns 503 when the cache backend
  cannot be read or no provider is composed.
- The live Chromium suites are opt-in: set `WEBLENS_LIVE_BROWSER=1` and, when
  Chromium is installed outside Playwright's default cache, set
  `PLAYWRIGHT_BROWSERS_PATH` to the cache directory. The host `BROWSER.md` test
  commands run from the repository root.

## What it will not do

It does not solve CAPTCHAs, does not reuse an existing Chrome profile, does not
execute downloads, and does not give unrestricted desktop control. A challenge
is reported as `blocked`; it is never worked around. The legacy fetch/search
path keeps an optional `captcha_solver_hook` on `SafeFetcher`; the governed
browser never calls that hook, and it is not reachable from browser tools.

Engine scope, stated plainly:

- **No from-scratch JavaScript engine or layout renderer.** JavaScript is
  executed by Chromium (or the operator's browser), never by WebLens itself.
  The `native` engine is a static HTTP reader (no JS execution, no renderer,
  no screenshot/PDF/cookies/evaluate, no forms typing); it is not a
  replacement for Chromium on script-driven pages and warns `static_shell`
  when a page looks like an empty JS shell. The `devtools` engine is WebLens'
  own live client: it launches an installed Chrome/Chromium/Edge and speaks
  the DevTools Protocol over a stdlib WebSocket with no Playwright or Node
  dependency, but the JS engine and renderer are still the browser's.
- **No CDP/WebDriver server.** The `cdp` backend is a *client* that attaches to
  a Chrome debugging port the operator started on loopback, and `devtools`
  only drives a browser WebLens launched itself on a throwaway loopback
  profile; WebLens does not expose a debugging server of its own.
- **No multi-tab, iframe, upload or download tools.** Sessions own one page
  and one isolated context. File inputs and downloads are not exposed as tools.
- **No unsandboxed code in pages.** `evaluate` is off by default, bounded to
  4,000 characters, approval-gated and unavailable on `native`; screenshots
  and PDFs are refused on pages with secret fields or a pending sensitive
  approval because pixels can carry a password the text redaction strips.
- **Not BrowserGym/WebArena parity and not a benchmark against dedicated
  browser engines.** The local benchmark compares the governed runtime with a
  naive Playwright script on fixtures; it is not a browser-engine conformance
  score.
- **`weblens page` is a one-shot read**, not a REPL: it opens one isolated
  session, prints one bounded view (optionally one `--eval`, screenshot or
  PDF), closes the session and exits. Code execution (`run`/`--save` replay
  scripts) is deliberately not provided; the decision loop or explicit steps
  are the automation surface.

## Seeded local benchmark

`weblens/benchmarks/browser_benchmark.py` runs 30 seeded deterministic
local-fixture tasks per scenario per arm against one `127.0.0.1` origin: the
governed runtime versus a direct Playwright script. Both controllers are
scripted (tokens = 0), the browser is warm, one warm-up round is discarded, and
the arms run in alternating order by seed to avoid a simple time-order
confound. Environment: Python 3.14.0, Windows-11-10.0.26300-SP0, Playwright
1.65.3. Results: `weblens/benchmarks/results/browser_benchmark.{json,md}`.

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
cd weblens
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

## Scraping-view benchmark

`weblens/benchmarks/scraping_benchmark.py` times the read-only scraping views
(`markdown`, tables JSON/CSV, links, metadata, structured_data, tree, forms,
scoped HTML, nested extraction) per engine on loopback fixtures, with fixture
assertions for every view. All checks passed 10/10 in every arm (10 runs,
one warm-up discarded, adblock disabled, tokens = 0):

| engine | article navigate p50 ms | article markdown p50 ms | 200-card extract p50 ms | large markdown p50 ms |
| --- | --- | --- | --- | --- |
| native | 5.3 | 1.2 | 13.8 | 16.4 |
| devtools | 368.8 | 6.3 | 16.3 | 20.5 |
| chromium | 904.3 | 9.9 | 18.4 | 22.2 |

Results: baseline `weblens/benchmarks/results/2026-12-27_scraping_benchmark.{json,md}`
and after the optimization pass
`weblens/benchmarks/results/2026-12-27_scraping_benchmark_optimized.{json,md}`
(pre-optimization: native 36.8 / 19.1 / 216.5 / 223.4; devtools 475.8 / 22.6 /
249.7 / 219.3; chromium 930.2 / 24.5 / 202.4 / 212.8). Read-only views and
`extract` now use a lightweight document probe that skips the readability
snapshot they never consume and still defers to the exact full challenge
detector on any marker; the native loader reads only `<title>`; selector
sibling positions, parsed documents, CSS-to-XPath translations and markdown
block scores are cached with bounded LRUs. Full table and limits in
`docs/MEASUREMENTS.md`. Fixture assertions only, one machine, not a conformance
score and not a comparison against another product.

## Code map

| File | Role |
|---|---|
| `browser/engine.py` | `BrowserAdapter` protocol, hardened Chromium engine, pinned egress proxy, deterministic fake, `ActionKind`/approval sets and `build_browser_adapter` backend selection. |
| `browser/native.py` | `NativeEngine`: WebLens' own static engine (SSRF-checked `httpx` fetch per hop, adblock, challenge detection, lxml extraction; no JS/renderer). |
| `browser/cdp.py` | `CDPEngine` (attach with `connect_over_cdp`) and `cdp_endpoint_error`/`validate_cdp_url` loopback guard. |
| `browser/devtools.py` | Stdlib RFC 6455 WebSocket client, DevTools JSON-RPC connection and Chrome/Chromium/Edge launcher used by `browser_backend=devtools`. |
| `browser/devtools_engine.py` | `DevToolsEngine`: WebLens' own live engine (launches the local browser, CDP `Fetch` policy interception, adblock, settle probe, snapshot, actions, screenshot/PDF/cookies). |
| `browser/pagemeta.py` | Pure lxml helpers shared by every engine: metadata, links, tables, forms, JSON-LD and page outline. |
| `browser/adblock.py` | Adblock Plus/uBO-style request + cosmetic filter engine and bundled-snapshot loader. |
| `data/adblock/` | Bundled EasyList/EasyPrivacy-derived snapshot (gzip data + provenance + `NOTICE.md` licence). |
| `weblens/benchmarks/build_adblock_snapshot.py` | Offline maintainer script that regenerates the bundled snapshot. |
| `weblens/examples/adblock_live_probe.py` | Opt-in live probe over public sites with bundled lists or a local filter list. |
| `browser/runtime.py` | Sessions, leases, policy, budgets, approvals, verification, handoff, recovery hooks, `observe` paging, `find`, `wait_for`, `extract` and one-call `act`. |
| `browser/extract.py` | Declarative CSS extraction schema (`extract_from_html`, validation, transforms, `[REDACTED]` secret handling). |
| `browser/jobs.py` | Background goal runner; stops on `awaiting_approval`/blocked/unverified. |
| `browser/journal.py` | Secret-free JSONL task journal and uncertain-effect recovery report. |
| `browser/decision.py` | Provider-neutral bounded decision loop (no self-approval). |
| `browser/agent.py` | One-call goal runner shared by `weblens agent` and the MCP `browser_agent_run` tool; LLM env check, session lifecycle, provider ownership. |
| `browser/providers.py` | Decision provider adapter for six wire formats (OpenAI/Azure chat completions, Ollama `/api/chat`, Anthropic messages, Gemini generateContent, Cohere v2) with strict JSON parsing, bounded retries and credential isolation. |
| `browser/readiness.py` | Side-effect-light browser-stack readiness diagnostics for `doctor`. |
| `browser/dashboard.py` | Authenticated Starlette watch/approve surface, live activity feed and loopback local access. |
| `tray.py` | Opt-in Windows notification-area icon (ctypes) with a drawn lens icon and startup balloon that opens the live dashboard. |
| `skills.py` | Built-in skill catalog (playbooks) rendered as MCP prompts and `weblens skills` text. |
| `browser/redaction.py` | Shared secret-value redaction and secret-field detection. |
| `net/browser_proxy.py` | Loopback egress proxy used by Chromium (pinned DNS/SSRF validation). |
| `mcp_server.py` | `_install_browser_tools` — opt-in registration; `_install_skill_prompts` — skill prompts. |
| `weblens/benchmarks/browser_benchmark.py` | Seeded governed-vs-naive local benchmark. |

## Tests

```bash
pytest weblens/tests/test_browser_engine.py \
       weblens/tests/test_browser_adblock.py \
       weblens/tests/test_browser_out_of_scope.py \
       weblens/tests/test_browser_runtime.py \
       weblens/tests/test_browser_jobs.py \
       weblens/tests/test_browser_handoff.py \
       weblens/tests/test_browser_recovery.py \
       weblens/tests/test_browser_decision.py \
       weblens/tests/test_browser_agent.py \
       weblens/tests/test_browser_extract.py \
       weblens/tests/test_browser_dashboard.py \
       weblens/tests/test_browser_activity.py \
       weblens/tests/test_tray.py \
       weblens/tests/test_tray_desktop.py \
       weblens/tests/test_browser_mcp.py \
       weblens/tests/test_browser_native.py \
       weblens/tests/test_cli_page.py \
       weblens/tests/test_skills.py

# live Chromium suites (real browser binary required; set PLAYWRIGHT_BROWSERS_PATH
# when Chromium lives in a non-default cache)
WEBLENS_LIVE_BROWSER=1 pytest weblens/tests/test_browser_optional.py \
       weblens/tests/test_browser_live_security.py \
       weblens/tests/test_browser_hostile_live.py \
       weblens/tests/test_browser_adblock_live.py \
       weblens/tests/test_browser_dashboard_live.py
```

`test_browser_engine.py` runs the real engine against a stub Playwright, so the
proxy wiring, context hardening, route handler, settle probe and action
dispatch are all covered without a browser binary.
`test_browser_extract.py` covers the extraction schema grammar, `[REDACTED]`
secret handling, `observe(offset, limit)` paging, `find`, `wait_for` and
one-call `act` (read-only executes, click returns `waiting_approval`);
`test_browser_mcp.py` drives the same surface through MCP. `test_browser_activity.py` pins the live
activity feed (ring bounds, tenant scope, URL redaction, scroll/read/email
detail fields, excerpt cap, and the filter/search/expand panel), and
`test_tray.py` covers the opt-in tray menu, launcher selection and command
dispatch without a desktop session. `test_browser_out_of_scope.py` pins the
declared boundaries of the filter and challenge handling: local-only filter
lists (URL entries are never fetched), first-party ad limits, conservative
skipping of unsupported options, IDNA/IP host matching, challenge-detection
precision and the strict-CSP cosmetic fallback. `test_browser_optional.py` and
`test_browser_hostile_live.py` are the live Chromium tests and skip when the
extra or browser binary is absent. The hostile suite drives a local fixture
server and covers delayed verification, navigation invalidation, DOM drift,
challenge `blocked`, injection labelling, secret-field redaction with screenshot
refusal, download rejection, blocked subresources and expired approvals.

The Logfare adversarial suite is in `tests/test_browser_logfare.py`; crash and
restart tests are in `tests/test_browser_recovery.py`; provider-loop contracts
are in `tests/test_browser_decision.py`; the independent Stage-5 adversarial
suite is in `tests/test_browser_adversarial_s5.py`; the OpenAI-compatible
provider adapter tests (including all six wire formats) are in
`tests/test_browser_providers.py`; readiness diagnostics tests are in
`tests/test_browser_readiness.py`. `tests/test_browser_native.py` covers the
native engine (fetch, redirect/allowlist refusal, SSRF policy, adblock,
challenge detection, non-textual content, link-only interaction, idempotent
close), CDP loopback URL validation, backend selection, runtime document views,
evaluate gating/approval/bounded result and session capabilities;
`tests/test_cli_page.py` covers the one-shot `weblens page` command;
`tests/test_browser_devtools_transport.py` covers the stdlib WebSocket/CDP
transport; `tests/test_browser_devtools_engine.py` covers the devtools engine's
policy decisions and its opt-in live browser tests (loopback fixture only). The skill
catalog, its CLI and MCP prompt registration are in `tests/test_skills.py`.
`tests/test_tray_desktop.py` covers the tray icon/balloon/TaskbarCreated
sequence with fake Win32 libraries and the loopback local-access dashboard guard
(same-origin admission, cross-site refusal, CSRF/Origin on mutations, non-loopback
refusal). `tests/test_browser_dashboard_live.py` drives the real dashboard in
Chromium.
