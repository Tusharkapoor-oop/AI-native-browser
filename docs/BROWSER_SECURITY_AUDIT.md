# Browser Stack Adversarial Audit

Run date: 2026-12-05
Suite: `weblens/tests/test_browser_security.py`, `weblens/tests/test_browser_dashboard_security.py`
Result: **243 attacks executed, 243 pass. 5 real vulnerabilities found and fixed.**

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
regression tests; 1–5 and 8 were found by this pass.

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

**Fix.** Added `_numeric_ipv4()` to `weblens/net/ssrf.py`: a WHATWG-compatible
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
cd "C:\Users\ACER\Downloads\Broswer for ai agnets\weblens"
.\.venv\Scripts\python.exe -m pytest tests/test_browser_security.py tests/test_browser_dashboard_security.py -v
```

Full suite: `1559 passed, 2 skipped`. Coverage on `weblens/browser` and
`weblens/net/ssrf`: **92.6%**. `ruff` clean, `pyright` 0 errors.

---

## Residual risk (measured, not asserted)

1. **Playwright is not installed in this environment.** The real Chromium path —
   `BrowserEngine` — is exercised only against a stub. Every finding above is in
   code that runs regardless of engine, but the compliant-stealth init script and
   the challenge detector have no live validation here.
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
