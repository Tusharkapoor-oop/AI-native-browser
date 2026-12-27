# Browser Stack Adversarial Audit

Run date: 2026-12-05
Suite: `tests/test_browser_security.py`, `tests/test_browser_dashboard_security.py`
Result: **243 attacks executed, 243 pass. 6 real vulnerabilities found and fixed in this pass (findings 1–5 and 8); findings 6–7 were fixed earlier and re-verified as regression tests.**

Everything below is what the test suite proves, not what the design intends. Each
finding lists the attack, the vulnerable behaviour observed before the fix, the
fix, and the test that now holds the line.

---

## Summary table

| # | Severity | Boundary | Attack | Status |
|---|----------|----------|--------|--------|
| 1 | Critical | Egress | Navigate to loopback / cloud metadata with no per-session allowlist | Fixed |
| 2 | Critical | Egress | Decimal, hex, octal, and short-form IPv4 spellings (`2130706433`, `0x7f000001`, `127.1`) bypass the IP policy | Fixed |
| 3 | High | Egress | Adapter lands on a host the caller never named (redirect or hostile adapter) | Fixed |
| 4 | High | Dashboard | `Host` never checked on the UI route — DNS rebinding loads a working dashboard | Fixed |
| 5 | Medium | Policy | `Host` parsing mishandles `[::1]:8000`, `localhost.`, and `0.0.0.0` | Fixed |
| 6 | Medium | Budget | Typed-byte budget measured in characters, so multi-byte text overflowed 4× | Fixed |
| 7 | Medium | Mutation gate | Snapshot ref (`e3`) skipped mutation detection, so "Buy now" dispatched unapproved | Fixed |
| 8 | Low | Dashboard | Screenshot route reached the runtime with an empty lease | Fixed |

Findings 6 and 7 were fixed before this audit pass and are re-verified here as
regression tests; 1–5 and 8 (six findings) were found by this pass. Later rounds
are listed under Stages 3–6 below.

---

## Finding 1 — Egress policy never ran (critical)

**Attack.** Create a session with no `allowed_domains` (the default) and navigate
to `http://169.254.169.254/latest/meta-data/iam/security-credentials/`.

**Before.** `BrowserRuntime._check_domain` only compared the URL against the
session's allowlist. An empty allowlist means "any host", so the check passed.
`DestinationPolicy` existed and was applied by the HTTP fetch path, but the
browser runtime never called it. An empty allowlist therefore meant *any host at
all*, including loopback and the cloud metadata service.

**Fix.** `BrowserRuntime.__init__` now builds a `DestinationPolicy`, and
`_check_domain` calls `policy.check_url(url)` before the allowlist comparison. The
runtime no longer delegates its egress decision to the adapter. Covered by
`test_ssrf_internal_targets_rejected` (16 targets) and
`test_empty_allowlist_means_any_public_host_not_any_scheme`.

## Finding 2 — Non-standard IPv4 spellings bypass the IP policy (critical)

**Attack.** `http://2130706433/`, `http://0x7f000001/`, `http://017700000001/`,
`http://127.1/`, `http://0x7f.1/`, `http://127.0.1/`.

**Before.** `DestinationPolicy.check_hostname` used `ipaddress.ip_address`, which
accepts only dotted-quad. Every one of the above is rejected by `ipaddress` and
then treated as an ordinary DNS name, so the policy passed it through. Chromium's
WHATWG URL parser — and glibc's resolver, on Linux — accepts all of them as
`127.0.0.1`. The browser would have connected to loopback after the policy said
yes. On Windows, `getaddrinfo` happens to fail, so the hole was latent on the
development host and live in production on Linux.

**Fix.** Added `_numeric_ipv4()` to `src/weblens/net/ssrf.py`: a WHATWG-compatible
parser that folds hex, octal, dotted-short and bare-integer forms to a
dotted-quad, then hands the result to the existing `check_ip`. Applied in
`check_hostname` before any DNS name comparison. Covered by
`test_ssrf_ip_encoding_tricks_rejected_by_policy` (8 spellings) and
`test_ssrf_dns_rebinding_names_rejected_at_resolve` (names that resolve to
loopback, caught at `resolve()`).

This fix is in the **shared** network policy, so it hardens `extract_url`,
`crawl_site` and `deep_research` as well as the browser.

## Finding 3 — Adapter trust boundary (high)

**Attack.** An adapter reports a final URL different from the requested one — a
302 the adapter followed, or an adapter that simply lies.

**Before.** Only `BrowserEngine.navigate` re-checked the landed URL.
`BrowserRuntime.navigate` returned whatever the adapter observed. Any adapter
that is not the bundled engine — including a future one, a test one, or a
compromised one — was a single point of failure for the session's allowlist.

**Fix.** `BrowserRuntime.navigate` now compares `observation.url` to the requested
URL and, on mismatch, re-runs `_check_domain(..., redirected=True)`. A refused
landing rolls back both the step counter and the epoch, so an attack cannot burn
the caller's navigation budget. Covered by
`test_adapter_that_lands_off_allowlist_is_caught`,
`test_adapter_that_lands_on_loopback_is_caught_even_with_no_allowlist`,
`test_adapter_that_lands_on_an_allowed_host_is_fine`, and
`test_refused_redirect_does_not_consume_budget`.

## Finding 4 — DNS rebinding loaded the dashboard UI (high)

**Attack.** An attacker page whose domain resolves to `127.0.0.1` opens
`http://attacker.example/browser` in the victim's browser. The request carries
`Host: attacker.example` and reaches the loopback listener.

**Before.** `_Guard.gate` checked `host_ok` on every API route, but the `index`
route called `tenant()` and returned the HTML without ever calling `host_ok`. The
UI loaded. The API calls the UI then made would have been blocked, but the origin
was already attacker-controlled, and the key is present in the UI's own requests.

**Fix.** `index` now calls `guard.host_ok(request)` and returns 403 on failure.
Covered by `test_rebinding_hosts_are_rejected` (10 hostnames, including
`localhost.evil.com`, `127.0.0.1.nip.io`, `localtest.me`, and `0.0.0.0`).

## Finding 5 — `Host` parsing was string-shaped, not destination-shaped (medium)

**Attack.** `Host: localhost.` (trailing dot), `Host: [::1]:8000` (IPv6 with port),
`Host: 0.0.0.0`.

**Before.** `host.rsplit(":", 1)[0] if host.count(":") == 1 else host` returned
the whole string for any IPv6 authority, and treated `localhost.` as a different
name than `localhost`. The first broke IPv6 allowlisting; the second meant the
comparison was against spelling rather than destination.

**Fix.** `host_ok` now strips brackets for IPv6, splits the port only when there
is exactly one colon, strips a trailing dot, lowercases, and compares against a
normalised allowlist set. `localhost.` and `LOCALHOST` are accepted as the same
name; `0.0.0.0` is not. Covered by
`test_allowed_hosts_still_work`.

## Finding 6 — Typed-byte budget counted characters (medium)

**Attack.** Type 100 emoji through a 256-byte budget. Each is 4 bytes in UTF-8,
400 bytes total, but `len(value)` is 100.

**Fix.** `_byte_len()` measures `len(value.encode("utf-8", "surrogatepass"))` and
is used at both the prepare and the execute site. Covered by
`test_typed_byte_budget_measured_in_bytes_not_chars` and
`test_emoji_cannot_overflow_typed_budget`.

## Finding 7 — Snapshot ref bypassed the mutation gate (medium)

**Attack.** `prepare_action(kind="click", node="e3")` where `e3` is the "Buy now"
button. `is_mutating("e3")` finds no mutating word, so the action is classified
read-only and dispatches without approval.

**Fix.** `is_mutating` accepts `elements=` and resolves `e<N>` against the current
observation before classifying; `input_type in {submit, image}` and
`role == form` are also treated as mutating. `BrowserRuntime.prepare_action` now
fetches the observation's elements and passes them through. Covered by
`test_ref_bypass_is_closed`, `test_ref_to_submit_input_is_gated`, and
`test_ref_to_harmless_button_is_not_gated`.

## Finding 8 — Screenshot accepted an empty lease (low)

**Attack.** `GET /browser/api/screenshot/sess1` with no `lease` query parameter.

**Before.** The route passed `""` to the runtime, which rejected it as
`browser_lease_invalid`. The boundary held, but the dashboard accepted and
forwarded a structurally invalid request.

**Fix.** The route validates `session_id` and `lease` at the edge and returns 400.
Covered by `test_screenshot_requires_a_lease`.

---

## Boundaries that held on the first pass

These were attacked and did not break; they are locked in as regression tests.

* **Tenant isolation.** A foreign `session_id` plus the exact correct lease still
  cannot be read, navigated, or closed by another tenant. Session listing, goal
  listing, and `close_all` are tenant-scoped. (`test_other_tenant_cannot_*`, 7 tests)
* **Lease strength.** 32 random bytes base64-encoded; not derivable from the
  session id; constant-time comparison (`hmac.compare_digest`); a one-character
  near-miss fails identically to a total miss; a closed session is not reopened
  by its old lease. (5 tests)
* **Allowlist matching.** `notexample.com`, `example.com.evil.com`, `example.co`,
  `example.com@evil.com` are all refused; `docs.example.com` and `example.com.`
  are allowed. (`test_allowlist_escape_attempts_are_blocked`, 9 URLs)
* **Scheme restriction.** `file://`, `javascript:`, `data:`, `ftp://`,
  `gopher://`, `about:blank`, `chrome://`, `view-source:`, protocol-relative
  `//host`, and scheme-less `example.com` are all refused.
* **Credentials in URL and backslashes.** `https://evil.com\@example.com` is
  refused: Chromium rewrites `\` to `/` and would reach `evil.com` while
  `urlsplit` reports `example.com`.
* **Approval integrity.** Forged ids, forged hashes, hash from a different action,
  approval from a different action, replay after use, expiry, and document
  staleness all fail with the correct code. Hash is bound to tenant, session,
  node, and value. (11 tests)
* **Sensitive values.** Never present in the preview dict, the error text, the
  action hash, or the session listing; only the length is disclosed. (4 tests)
* **Injection-as-data.** SQL, path traversal, HTML, JNDI, SSTI, NUL bytes, and a
  100 KB node string round-trip unchanged and are never interpreted.
* **Concurrency.** 20 concurrent observes on one session serialise without error;
  concurrent close is idempotent; two sessions never share state; idle sessions
  are reclaimed.
* **Disabled runtime.** With `browser_agent_enabled=False`, every entry point
  raises `BrowserDisabled`.
* **Dashboard auth.** Missing, empty, whitespace, wrong-case, prefixed, suffixed,
  truncated, `Bearer`-without-token, and `Basic`-scheme credentials all fail.
  Tenant is derived from the key; a `tenant` field in the body is ignored.
  (`test_bad_credentials_are_rejected`, 10 headers × 2 routes)
* **CSRF.** Missing `X-WebLens-CSRF`, whitespace-only CSRF, and cross-site
  `Origin` are refused; `null` and `file://` origins are refused; origin
  lookalikes such as `localhost.evil.com` and `localhost@evil.com` are refused.
* **Homographs.** Cyrillic, fullwidth, punycode, ideographic-full-stop, and
  zero-width-space forms of `example.com` are all not `example.com`. (8 forms)

---

## Reproduce

```powershell
# From the repository root, after: pip install -e ".[dev,browser]"
python -m pytest tests/test_browser_security.py tests/test_browser_dashboard_security.py -v
```

At the first-pass snapshot: full suite `1559 passed, 2 skipped`. Coverage on
`weblens/browser` and `weblens/net/ssrf`: **92.6%**. `ruff` clean, `pyright`
0 errors. The current production-validation numbers are in
[PRODUCTION.md](PRODUCTION.md).

---

## Residual risk (measured, not asserted)

1. **Playwright was not installed during the first pass.** The real Chromium
   path — `BrowserEngine` — was exercised only against a stub then. This was
   superseded by Stage 4 (live hostile-fixture tests in real Chromium) and
   Stage 6 (live local benchmark); the first-pass findings above are in code
   that runs regardless of engine.
2. **DNS rebinding against the browser itself is not tested live.** The policy
   resolves and pins the IP before connecting (`resolve()` rejects if any answer
   is private), which is the correct defence, but the live path is unexercised.
3. **`check_port` restricts to 80/443.** This is a policy choice, not a
   vulnerability, but it means a session cannot reach a legitimate site served on
   a non-default port unless private networks are enabled.
4. **The stealth init script is best-effort.** It removes `navigator.webdriver`
   and seeds `window.chrome`, `languages`, and `plugins`. No automated browser
   detection is defeated by it beyond trivial checks, and it should not be
   described as an anti-detection guarantee.

---

# Later adversarial rounds (Stages 3–6)

The sections above are the first pass (2026-12-05). The following rounds were run
against the runtime, the journal, the decision loop, the goal runner and the real
headless Chromium engine.

## Stage 3 — Logfare adversarial suite

`tests/test_browser_logfare.py` (96 tests) attacks the documented contracts from
the outside: tenant isolation, lease/epoch fencing, allowlist and egress
normalisation, approval replay/rebinding/expiry, DOM drift and stale refs,
redaction boundaries, handoff, screenshot gating, dashboard auth/CSRF/Host/Origin,
and hostile page content. These attacks hold against the current code and remain
as regression tests; they are not a claim that the surface is free of bugs.

## Stage 4 — Hostile fixtures in real Chromium

`tests/test_browser_hostile_live.py` (9 tests, `WEBLENS_LIVE_BROWSER=1`) runs a
local fixture server in real headless Chromium through `BrowserEngine` and the
pinned `BrowserEgressProxy`: delayed verification, navigation invalidation, DOM
drift, challenge → `blocked`, injection labelling, secret-field redaction with
screenshot refusal, download rejection, blocked subresources, and expired
approvals. `test_browser_live_security.py` covers proxy/SSRF/redirect escapes on
the live path. LIVE tests are skipped (not silently passed) when Chromium is
unavailable.

## Stage 5 — Independent adversarial review

`tests/test_browser_adversarial_s5.py` (53 tests) was written by a separate
adversarial tester with instructions to treat failures as suspected production
defects. It attacked hostile free-form journal fields, non-UTF-8 input,
fragment-borne URL secrets, secret elements typed into without the `sensitive`
flag, retention/compaction against unreviewed uncertain effects, multi-writer
journals, unusable journal paths, untyped provider input, and `close_on_finish`
on paused paths.

Fourteen defects were found and fixed in `net/client.py`, `browser/redaction.py`,
`browser/journal.py`, `browser/runtime.py`, `browser/engine.py`,
`browser/decision.py` and `browser/jobs.py`:

| Area | Defect found | Fix now held by tests |
|---|---|---|
| Journal privacy | Free-form journal fields could retain lease/approval/secret values or URL fragments; an unencodable URL could make journal writes fail open | Bounded, sanitised journal values; fragments and secret query values stripped; pre-dispatch write failure fails closed |
| Journal durability | Compaction could evict an unreviewed `uncertain` effect; unfinished entries were not bounded; a second writer could overwrite another worker's in-flight effect; duplicate/out-of-order records reopened resolved effects; restart counted interrupted items twice | `uncertain` is not terminal and is always kept; active and resolved entries bounded separately; per-path locks + disk refresh before append; monotonic state transitions |
| Journal diagnostics | An unusable journal path silently disabled recovery | Runtime construction fails; `recovery_report` reports `journal_enabled=True` + non-empty `journal_error`; pre-dispatch dispatch is refused when the journal is unwritable |
| Secret typing | Typing into a detected secret field without `sensitive=True` could be prepared without a gate and echoed in errors/journals | Auto-sensitive, gated, redacted at observation, snapshot and journal/error boundaries (`value_length` only) |
| Pre-dispatch failures | A local adapter rejection (`BrowserStaleElement` / `BrowserActionRejected` / `ValueError` / `TypeError`) was journaled as an `uncertain` effect and gated later work | Journaled `failed, dispatched=False`; only ambiguous mid/post-dispatch errors or cancellation become `uncertain, dispatched=True` |
| Decision loop | Non-string predicates, invalid/reserved kinds, non-`Decision` provider returns and empty providers were not uniformly fail-closed; step kind could misrecord dispatch; failed dispatch steps could vanish from history | Strict validation and fail-closed stops; step kind records what dispatched; failed dispatch recorded in history |
| Session lifecycle | `close_on_finish` could invalidate the approval ticket it had just returned, close a session under takeover, or close on `needs_review` | Closes only on normal completion; never on `awaiting_approval`, `awaiting_human`, `uncertain`, `needs_review` or active handoff |
| Concurrency | Concurrent double-dispatch of one approval could dispatch twice | Approval consumption is atomic before dispatch; one dispatch per approval |
| Takeover/screenshot | Screenshot was allowed during manual takeover; takeover timeout did not clear the ticket/advance the epoch; refused dispatch still wrote a journal effect | Screenshot refused under takeover; timeout clears ticket and advances epoch; refused dispatch writes no effect |

## Stage 6 — Benchmark validity audit

The local fixture benchmark (`benchmarks/browser_benchmark.py`) was
reviewed and corrected before publishing numbers: 30 seeds per scenario per arm,
warm browser, one discarded warm-up, arms interleaved by seed, server-side
completion signal, and a drift fixture that replaces the pay button with the
same label posting to a different endpoint. Results are in
`benchmarks/results/browser_benchmark.{md,json}`. Scope limits are stated with the
numbers: deterministic local fixtures only, scripted controllers (0 tokens), no
BrowserGym/WebArena/OSWorld evaluation, no real-LLM end-to-end run, and no
leadership claim. The drift and crash-recovery rows are mechanism checks; the
naive arm is deliberately written without a drift check or a journal.

## Later engine backends, document getters and the evaluate gate

No new privileged route was added: sessions, leases/epochs, allowlists,
`DestinationPolicy` (SSRF), approvals, budgets and challenge stops stay in
`browser/runtime.py` and apply identically to all four `WEBLENS_BROWSER_BACKEND`
values. What changed at the engine boundary:

- **`devtools` (WebLens' own live engine).** `browser/devtools.py` is a stdlib
  RFC 6455 WebSocket client plus a Chrome/Chromium/Edge launcher (throwaway
  profile, loopback-only DevTools endpoint, process killed on close/failure);
  `browser/devtools_engine.py` intercepts every request with CDP `Fetch` and
  applies the same session allowlist, `DestinationPolicy`, adblock filter and
  challenge detection as the Chromium engine, closes popups opened by a
  session, fails closed on interception errors, maps cross-origin navigations
  to domain violations and keeps the same snapshot/generation rules so stale
  refs are refused. `browser_executable` is operator-configurable
  (`WEBLENS_BROWSER_EXECUTABLE`); `browser_executable_not_found` is reported by
  `weblens doctor`, and a missing binary fails the session with a typed error
  rather than a fake success. Unit tests script the connection; live tests use
  a loopback fixture and skip (not pass) when no browser binary exists.
- **`cdp`.** Attaches only to a loopback endpoint (`127.0.0.1`, `localhost`,
  `[::1]`) with an explicit port and no credentials; non-loopback, malformed
  or credential-bearing URLs are refused at construction and reported by
  `weblens doctor` as `cdp_endpoint_invalid`. WebLens does not ship or expose
  a CDP/WebDriver/BiDi server.
- **`native`.** Static `httpx` fetch checked by `DestinationPolicy` on the
  initial URL and every redirect hop (max 5), adblock, challenge detection and
  lxml extraction. No JavaScript executes; `observe` sets `rendered=false` and
  warns `static_shell` on script-only pages; `type`/`submit`/`select`/`check`/
  `evaluate` raise `browser_action_rejected` instead of pretending.
- **Document getters.** `browser_html`, `browser_links`, `browser_metadata`,
  `browser_tables`, `browser_forms`, `browser_tree`, `browser_structured_data`
  and `browser_cookies` are read-only and parse the current HTML through one
  shared lxml module (`browser/pagemeta.py`) so every engine returns the same
  shape; form getters return names/types/labels and never field values, and
  cookie values are redacted. `browser_screenshot` / `browser_pdf` return
  `unsupported` on engines that do not render (`native`), and PDF stays
  refused on visible or sensitive pages.
- **`browser_evaluate` (opt-in).** Off unless
  `WEBLENS_BROWSER_EVALUATE_ENABLED=true`; goes through the same prepare /
  approval / consume-before-dispatch path as a click (no self-approval, no
  free-form execution from the dashboard), expression capped at 4,000
  characters, result returned as bounded JSON, never available on `native`
  and never verified without a deterministic post-condition. `weblens page
  --eval` treats the explicit flag as the operator's one approval and closes
  its isolated session on exit.

## Residual risk after later rounds

1. **External evaluations are unrun.** No BrowserGym/WebArena-style benchmark,
   real hosted/local LLM end-to-end run, or OSWorld-style desktop task has been
   validated here. `OpenAICompatibleProvider` is tested against a mock transport
   and strict contract tests, not a live model.
2. **Anti-detection is still best-effort.** Challenge pages are reported as
   `blocked` and never worked around; do not present the init script as a
   guarantee.
3. **Non-default ports remain blocked by policy** unless private networks are
   enabled.
4. **Python 3.14 + Bandit environment quirk**: the local 3.14 venv hung on
   Bandit import; static security analysis was run under Python 3.13
   (`bandit 1.9.4`) with medium+ severity as the gate.
5. **Dashboard is loopback-oriented.** It is authenticated and CSRF/Host/Origin
   gated, but it is not a multi-user internet-facing console; bind it to
   loopback.
6. **Engine coverage is uneven.** The live hostile-fixture suite drives only the
   default `chromium` engine; `devtools` has scripted-connection unit tests plus
   live loopback tests that skip without a local browser binary; `cdp` has only
   the loopback-endpoint guard tested offline; `native` has no JavaScript and
   says so. No engine bypasses challenges, and the engine benchmark
   (`benchmarks/results/2026-12-27_engine_benchmark.*`) is one loopback origin
   on one shared machine (devtools `large` had one 6.8 s outlier in 10 runs).
7. **`browser_evaluate` runs page JavaScript by design when opted in.** It is
   off by default, approval-gated, bounded and refused on `native`, but an
   operator who enables it and approves an expression is trusting model-authored
   JavaScript inside the same isolated, egress-proxied page the browser already
   runs — it is not a sandbox escape and does not widen network access beyond
   the session's allowlist and `DestinationPolicy`.
