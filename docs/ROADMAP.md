# Roadmap

This roadmap is ordered by the project's stated priorities: no fake accuracy,
accuracy, tokens, then latency. Items without a measurement plan are not
promises.

## P0 - close the measurement gaps

1. **Run Brave on the same dataset.** Tavily was measured in
   `benchmarks/results/2026-10-23_tavily.json`: accuracy gates cleared, both
   search latency gates missed. Brave is the remaining keyed provider. Success
   criterion: keep the accuracy gain while getting search p50/p95 under
   1.5/5 s, with zero budget/citation violations. If Brave does not win, keep
   the keyless default and Tavily as an optional accuracy-first profile.
2. **Add human relevance labels.** A second judgment per answerable query
   (`relevant`, `partially relevant`, `irrelevant`) plus a short reason. Report
   both labelled-domain precision and human precision; do not merge them.
3. **Report cold and warm latency.** Cold start is measured in
   `benchmarks/results/2026-10-23_cold_start.*` (low CPU load, high disk
   activity). Search envelopes are not cached yet; add the TTL cache in item 11,
   then run the same 58 queries against a warm cache. Keep the cold run as the
   conservative gate.
4. **Re-run the headline configuration.** `2026-10-21_final2` is the current
   keyless headline and still fails three gates. A Brave run and repeated runs in
   different network windows are needed to separate provider variability from
   router quality.

## P1 - accuracy and evidence quality

5. **Conflict detection with data.** Expand the conflicting set to at least 30
   queries covering numbers, dates, versions, and ranges. Only then change the
   detector. Target: recall at least 0.6 with no more than one false positive on
   the answerable set.
6. **Answer-support evaluation beyond term containment.** Add a small manually
   scored rubric (does the finding answer the question?) and report inter-rater
   agreement if a second reviewer is available.
7. **No-result calibration.** Add adversarial unanswerable queries with real
   pages, jokes, near-miss entities, and numeric lookalikes. Keep the current
   0.9 subset result honest; do not generalize it.
8. **Provider-specific parsing tests.** Record sanitized fixtures for DDG,
   Mwmbl, and Wikipedia so parser regressions are caught offline.

## P2 - latency and UX

9. **Early-return fusion.** Return once the primary provider supplies the
   requested number of results and a short grace period expires, instead of
   waiting for every low-priority provider. Measure accuracy before/after; do
   not adopt on latency alone.
10. **Hedge slow providers.** Start a secondary path only after the primary
    misses its p50, with a strict cap. Measure duplicate work and provider
    throttling.
11. **Warm-cache fast path.** Cache full search envelopes (not only HTTP
    responses) with a short TTL and expose `cache_age_s` so callers know the
    freshness. Measure hit rate and staleness.
12. **Stream progress for research.** MCP progress notifications could make a
    15-19 s research call less opaque, but the current SDK/client support must
    be verified first; do not invent a protocol feature.

## P3 - security and operations

13. **Browser process isolation and audit.** The optional browser now routes
    page traffic through a loopback egress proxy that resolves and pins each
    destination, with unit tests for HTTP, `CONNECT`, and private refusal. The
    proxy is still in-process and unaudited. Add a separate low-privilege
    browser/proxy process or a network namespace, then commission an independent
    review. Do not call the browser "SSRF-safe" before that.
14. **Cache size limit and purge command.** Implemented:
    `WEBLENS_CACHE_MAX_BYTES` evicts oldest entries by logical payload size, and
    `weblens cache stats` / `weblens cache purge [--all]` inspect and clear only
    the WebLens SQLite rows. The cap is logical payload, not a hard disk quota;
    SQLite/WAL overhead is reported as `file_bytes`. Tests cover eviction,
    expiry purge, full clear, and the disabled-cache no-op.
15. **Per-client rate limit for HTTP.** A token bucket on tool calls; useful when
    more than one local client shares one provider quota.
16. **Official MCP conformance run.** The 0.1.16 active suite was run on
    2026-10-27 and the exact results are published in `PROTOCOL.md` and
    `benchmarks/results/2026-10-27_mcp_conformance.md`. Remaining work: make the
    run a reliable CI gate on Windows (the Node runner asserts after saving
    results), and decide whether to provide fixture tools or a filtered baseline
    for the optional-capability scenarios. Keep the message-level claims; do not
    call the server fully conformant.

## P4 - packaging and portability

17. **Linux/macOS smoke tests.** The code is OS-independent, but only Windows 11
    was measured. Add CI jobs for Ubuntu and macOS and record any platform
    differences.
18. **Single-file Windows installer (optional).** Only if users cannot run
    `uv`. PyInstaller/Nuitka packaging increases size and AV false positives;
    measure startup and binary size first.
19. **Client examples.** Add tested configs for Roo Code, Cline, Continue,
    Claude Desktop, and one HTTP client. Keep them in `docs/CLIENTS.md` until a
    client-specific file is verified.

## Browser engine breadth (post-Blood comparison)

The `native` static engine, `devtools` owned live engine, `cdp` attach backend,
document getter tools, opt-in `evaluate`, one-shot `weblens page` and
multi-provider LLM wires are implemented and covered by tests; the raw
native-vs-devtools-vs-Chromium comparison is in
`benchmarks/results/2026-12-27_engine_benchmark.json`. Scraping parity with
Blood's views is implemented too: `browser_markdown` (`weblens page --view
markdown`), CSV tables with span expansion, selector-scoped links/HTML/tables,
richer metadata (icons, feeds, dates, JSON-LD, schema.org microdata) and a
nested/mapping extraction schema with `all`/`list`, regex substitution and
Markdown fields. The scraping views are timed per engine on local fixtures in
`benchmarks/results/2026-12-27_scraping_benchmark.json` and, after the
document-probe/caching optimization pass,
`benchmarks/results/2026-12-27_scraping_benchmark_optimized.json` (all fixture
checks pass 10/10 on native, devtools and Chromium; p50 on native article
markdown fell 19.1 -> 1.2 ms, 200-card extract 216.5 -> 13.8 ms, large
markdown 223.4 -> 16.4 ms, article navigation 36.8 -> 5.3 ms; devtools and
Chromium views also dropped to single-digit ms / ~20 ms, but their navigation
is still dominated by the real browser). Remaining items, in priority order:

- **Multi-tab / iframe / upload / download tools.** Sessions own one page and
  one isolated context today. Add only with the same lease/approval/allowlist
  rules; uploads must stay an explicit approval with a bounded local file
  policy and downloads must stay refused by default.
- **Live multi-vendor LLM wire run.** The Ollama/Anthropic/Gemini/Azure/Cohere
  wires are contract-tested only; record one live run per wire with the same
  decision contract before claiming vendor support.
- **Live-LLM end-to-end benchmark.** The decision loop has no live-model
  benchmark in this repo; a scripted run is not a substitute.
- **Streaming / tool-calling LLM loop.** Every wire uses the one bounded
  decision JSON contract today; add streaming only with a verified protocol
  and the same approval/verification gates.
- **Browser process isolation and an independent audit** (item 13 above)
  remains the top browser security item.
- **Raw parser and speed parity (Blood gap).** WebLens still parses HTML with
  lxml and needs a real browser for script-built DOM; Blood's own HTML5 parser,
  JS/layout engine and self-reported ~2.1x rendered-page speed (its claim, not
  reproduced here) are not matched and are not planned (see below). Scraping
  helpers are best-effort structural conversions, not layout-aware rendering.

## Explicitly not planned

- **A from-scratch JavaScript engine or layout engine.** Chromium and the
  operator's/local Chrome/Edge remain the JavaScript engines; WebLens' own
  `native` engine is a static reader and its `devtools` engine is a client for
  the locally launched browser, both documented as such.
- **A CDP/WebDriver/BiDi server.** WebLens is a governed client, not a browser
  automation server.
- **A REPL with free-form code replay.** `weblens page` is a one-shot read; the
  bounded decision loop or explicit steps are the automation surface.
- **LLM answer synthesis in the server.** It duplicates the caller, adds
  hallucination risk and cost, and was not measured to improve support.
- **A vector database or embedding reranker.** No labelled data justifies it.
- **Unbounded crawling or a search-engine-scale index.** Out of scope and
  hostile to small sites.
- **Scraping providers that disallow it in `robots.txt`.** Use their official
  API or omit them.
- **Tuning gate thresholds to make the current run green.** Fix the behavior or
  document the miss.

## Definition of done for v0.2

- One keyed provider measured on the same dataset, with raw rows.
- Human relevance column added and reported separately.
- Cold and warm latency reported.
- Conflict recall measured on at least 30 labelled cases.
- Final full run and final cold-start run committed.
- No unmeasured claim in the README, report, or comparison matrix.
