# Measurements

Every number in the README comes from a committed result file in
`benchmarks/results/`. This page records the method and the run history so a
reader can recompute or challenge the numbers.

## Environment

- Windows 11, 16 GB RAM, NVIDIA RTX 3050 6 GB (the GPU is not used by WebLens).
- CPython 3.14.0 via `uv`.
- `mcp` 2.3.0, `httpx` 0.28.1, `httpcore` 1.0.9, `trafilatura` 2.3.1,
  `tiktoken` 0.14.0, `ruff` 0.17.1. The optional browser extra used
  `playwright` 1.64.0.
- Home network; no VPN or external HTTP proxy. The optional browser uses a
  WebLens loopback egress proxy for destination validation. The headline keyless
  runs used no provider API key. A separate Tavily run used a key in the local,
  gitignored `.env`; the key is not recorded in any result.
- Tokenizer for every token number: `tiktoken` `cl100k_base`.

The machine is a laptop, not an isolated benchmark host. Latency includes
provider throttling, DNS, and Wi-Fi variance. The timestamp is UTC.

## Dataset

`benchmarks/queries.jsonl` contains 58 hand-written English queries:

| category | count | purpose |
| --- | --- | --- |
| `docs` | 18 | Official documentation answers; also used for extraction sampling |
| `current_facts` | 10 | Recency-sensitive facts with expected dates/terms |
| `niche_technical` | 12 | Less common programming/tooling questions |
| `unanswerable` | 10 | Fictional, future, proprietary, or joke premises |
| `conflicting` | 8 | Planted numeric contradictions across sources |

Each row has `id`, `category`, `query`, `answerable`, expected answer terms, and
(where applicable) `relevant_domains` / `relevant_url_prefixes`. The labels are
the author's, not independently adjudicated.

## What one benchmark run does

`python -m benchmarks.run`:

1. Constructs the service and MCP server; measures schema tokens.
2. For every query: calls `web_search` with `max_results=5`, `max_tokens=600`.
3. Calls `deep_research` with `max_tokens=900` for every query.
4. For the first 6 `docs` queries that returned a result: calls `extract_url`
   with `max_tokens=1200` on the first result.
5. Records the raw payload, statuses, provider failures, and wall-clock
   milliseconds in JSON.
6. Checks hard gates and returns exit code 1 on any breach.

`--fresh-cache` deletes `benchmarks/.cache` first. The benchmark is sequential
by design; it does not simulate concurrent users.

## Metric definitions

- **search precision@n**: relevant returned URLs / all returned URLs across
  answerable queries. A URL is relevant only if it matches a labelled domain or
  URL prefix. Missing results reduce the denominator, so read it with top-3.
- **top-3 authoritative**: answerable queries with at least one labelled result
  in the first three positions / 40 answerable queries.
- **research answer support**: queries whose verbatim findings contain the
  labelled answer terms / 30 queries with answer terms. It is a term check, not
  a correctness judgment.
- **status match**: agreement between the expected evidence state and the
  returned status, where the dataset defines one.
- **no-result accuracy**: unanswerable queries returned as
  `no_reliable_result` / 10.
- **conflict recall**: conflicting queries flagged `conflicting_sources` / 8.
- **p50 / p95**: nearest-rank percentiles over all non-error calls in the run,
  including provider waits and cache misses.
- **schema tokens**: compact `tools/list` JSON for all four tools, counted with
  `cl100k_base`.

## Run history

| run | configuration | precision | top-3 | support | no-result | conflict | search p50/p95 | extract p50/p95 | research p50/p95 | gates |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `2026-10-21_mwmbl_filter` | fallback, Mwmbl added | 0.1711 (32/187) | 0.50 (20/40) | 0.9333 (28/30) | 0.10 (1/10) | 0.00 (0/8) | 2118 / 10027 | 171 / 1664 | 8269 / 23477 | fail |
| `2026-10-21_guard_subset` | guard subset (28 queries) | 0.1875 (15/80) | 0.3333 (6/18) | 1.00 (18/18) | 0.80 (8/10) | n/a | 3361 / 3529 | 940 / 1652 | 7923 / 13291 | fail |
| `2026-10-21_fuse_guard` | fuse, short deadlines | 0.0966 (17/176) | 0.30 (12/40) | 0.8667 (26/30) | 0.90 (9/10) | 0.00 (0/8) | 2023 / 2520 | 752 / 1754 | 9037 / 15429 | fail |
| `2026-10-21_final` | fuse, restored DDG, degraded network | 0.1238 (13/105) | 0.225 (9/40) | 0.5667 (17/30) | 0.90 (9/10) | 0.00 (0/8) | 2417 / 3523 | 1561 / 2226 | 7792 / 15394 | fail |
| `2026-10-21_final2` | fuse, DDG 3.5 / Mwmbl 2.5 / Wikipedia 4.0 s | 0.1461 (26/178) | 0.35 (14/40) | 0.7333 (22/30) | 0.90 (9/10) | 0.00 (0/8) | 2512 / 4023 | 641 / 3214 | 8573 / 18637 | fail |
| `2026-10-23_tavily` | Tavily only, fresh cache | 0.2618 (50/191) | 0.65 (26/40) | 0.9667 (29/30) | 0.80 (8/10) | 0.00 (0/8) | 2872 / 5580 | 275 / 1489 | 7271 / 13693 | fail |

`final` is retained as an example of provider degradation: on that run,
DuckDuckGo, Mwmbl, and Wikipedia all timed out on a large fraction of queries.
It is not the headline number and should not be compared directly with a healthy
run.

`final2` is the current headline. It used a fresh cache and the accuracy-first
deadlines. It passes token, citation, uncalibrated-field, answer-support,
no-result, search-p95, extract, research-p95, and schema gates. It fails
labelled-domain precision (0.1461 vs. 0.25), top-3 authoritative (0.35 vs. 0.60),
and search p50 (2512 ms vs. 1500 ms). The command therefore exits 1; that is the
intended behavior.

The `final2` JSON has identical `started_at` and `finished_at` values because the
harness at that time recorded the finish timestamp too early. The per-call rows,
latencies, and summary were unaffected; `benchmarks/run.py` records the timestamp
after the run for future results.

## Keyed provider run: Tavily

Tavily was run as the only search provider with a fresh cache:

```powershell
$env:WEBLENS_SEARCH_PROVIDERS="tavily"
uv run python -m benchmarks.run --fresh-cache --out benchmarks/results/2026-10-23_tavily.json
```

The key was supplied through the local, gitignored `.env`; it is not in the
result file. The run took 10 minutes 10 seconds and used no keyless provider.

| metric | measure | gate | result |
| --- | --- | --- | --- |
| precision@n | 0.2618 (50/191) | ≥ 0.25 | pass |
| top-3 authoritative | 0.65 (26/40) | ≥ 0.60 | pass |
| answer support | 0.9667 (29/30) | ≥ 0.60 | pass |
| no-result accuracy | 0.80 (8/10) | ≥ 0.75 | pass |
| conflict recall | 0.00 (0/8) | reported | gap |
| search p50 / p95 | 2872 / 5580 ms | p50 < 1500, p95 < 5000 | **fail both** |
| extract p50 / p95 | 275 / 1489 ms | p50 < 2500, p95 < 8000 | pass |
| research p50 / p95 | 7271 / 13693 ms | p95 < 20000 | pass |

This is the first recorded run that clears both accuracy gates. It does not
become the default: it requires a key, and it misses both search latency gates.
It is an accuracy/latency trade-off, not a free win. The no-result result also
drops from 9/10 to 8/10 (`no-06` returns `partial` and `no-10` returns `ok`),
which is a reminder that the provider changes more than ranking. The precision
denominator is 191 returned URLs for Tavily versus 178 for `final2`, because
Tavily filled all five slots on more queries; compare the raw counts, not only
the ratios.

This is one live run against 58 labelled queries, not a controlled Tavily-vs-
keyless A/B. Provider load, network conditions, and the labels can all move the
numbers. Do not convert it into a general claim about Tavily's quality.

## Commands

```powershell
uv run python -m benchmarks.run --fresh-cache --out benchmarks/results/2026-10-21_final2.json
uv run python -m benchmarks.cold_start --runs 3 --out benchmarks/results/2026-10-23_cold_start.json
uv run python benchmarks/browser_smoke.py --runs 3 --https-check --out benchmarks/results/2026-10-27_browser_smoke.json
uv run weblens tokens --pretty
```

The result `.json` is the source of truth. The `.md` beside it is generated from
the JSON and is convenient for review only.

## Cold start

`benchmarks.cold_start` launches fresh interpreters for:

- importing `weblens.service`;
- constructing the service and MCP server;
- loading `tiktoken` and counting a first string.

It also measures one Wikipedia network search, three repeated searches that use
the provider HTTP response cache after the first network call, one network
extraction of `https://example.com/`, and three HTTP-cache extraction hits. The
network samples are single observations, not percentiles. Search envelopes are
not cached; only provider HTTP responses and page fetches are.

Result: [`benchmarks/results/2026-10-23_cold_start.json`](../benchmarks/results/2026-10-23_cold_start.json)
(generated Markdown beside it).

| metric | median | min | max |
| --- | --- | --- | --- |
| import `weblens.service` | 471.3 ms | 467.5 ms | 494.0 ms |
| service + MCP server ready | 2290.5 ms | 2006.9 ms | 2491.4 ms |
| first `count_tokens` (tiktoken load) | 320.1 ms | 211.1 ms | 390.6 ms |
| search, Wikipedia network (single sample) | 2121.0 ms | | |
| search, repeated through HTTP cache (3 samples) | 7.4 ms | 6.3 ms | 8.2 ms |
| extract network (single sample) | 1779.0 ms | | |
| extract, HTTP cache + reparse (3 samples) | 5.3 ms | 4.9 ms | 6.2 ms |

The run was taken at low CPU load but with high disk activity, and the OS file
cache was warm. Startup is sensitive to disk, antivirus, and memory pressure.
Treat the table as a single-machine observation, not a startup guarantee. Do not
compare these numbers with the benchmark p50/p95 rows, which measure per-call
latency in an already-running process.

## Browser smoke test

`benchmarks.browser_smoke` starts a local HTTP server that serves an HTML shell
with `<div id="app">` and an inline script, then extracts it through the normal
service with `allow_browser=true`. It also checks that the same URL is refused
under the default private-network policy. The run uses three fresh WebLens
instances so each elapsed time includes Chromium launch; `--https-check` also
renders a public HTTPS page to exercise the proxy's `CONNECT` + TLS path.

```powershell
uv sync --extra browser
uv run playwright install chromium
uv run python benchmarks/browser_smoke.py --runs 3 --https-check --out benchmarks/results/2026-10-27_browser_smoke.json
```

Result: [`benchmarks/results/2026-10-27_browser_smoke.json`](../benchmarks/results/2026-10-27_browser_smoke.json).

| metric | value |
| --- | --- |
| runs | 3 |
| first extract including Chromium launch, median | 1761.5 ms |
| min / max | 1702.6 / 3413.0 ms |
| extract status / warnings | `ok` / `browser_rendered` |
| passages / tokens | 1 / 182 per run |
| proxy requests per run | 1 / 1 / 1 |
| rendered JavaScript text found | yes, all runs |
| same URL under default policy | `error` (`blocked_url`) |
| public HTTPS check | `ok`, 2117.9 ms, `Example Domain`, 1 proxy request |

This is a functional smoke test, not a page-corpus latency benchmark. Every
local run passed through the egress proxy. The proxy resolves and pins the
destination IP, but it is in-process and unaudited; see the browser residual in
the threat model. The 2026-10-24 run (median 2305.9 ms, public HTTPS 4846.1 ms)
is retained for comparison, as is the earlier single local run (2026-10-23,
3231.8 ms) taken before the proxy.

## Engine benchmark: WebLens native vs devtools vs Playwright Chromium

`benchmarks/engine_benchmark.py` drives the same governed `BrowserRuntime`
(leases, allowlist, SSRF policy, step budget, redaction) against one loopback
fixture origin with four fixtures (`static`, `redirect`, `js_app`, `large`
~100 KB). The only variable is the engine behind the runtime:

- `native`: WebLens' static HTTP + lxml engine (no browser process).
- `devtools`: WebLens' own live engine, which launches a local Chrome/Chromium
  and speaks the DevTools Protocol over a stdlib WebSocket (no Playwright/Node).
- `chromium`: Playwright-launched headless Chromium.
- `cdp`: skipped unless `--cdp-url` points at a loopback debugging port.

Adblock is disabled for all arms so the comparison is not dominated by
filter-list load time, and no model is called (tokens = 0). Browser launch is
measured once as the cold first navigate and excluded from the warm percentiles
by a discarded warm-up session.

```powershell
python benchmarks/engine_benchmark.py --runs 10 --out benchmarks/results/2026-12-27_engine_benchmark.json
```

Result: [`benchmarks/results/2026-12-27_engine_benchmark.json`](../benchmarks/results/2026-12-27_engine_benchmark.json)
(Windows 11, CPython 3.14.0, Playwright 1.65.3; devtools arm used the
Playwright-downloaded `chromium-1259` binary; 10 runs per scenario per engine,
warm-up discarded; the machine was shared with other local test runs).

| engine | scenario | navigate p50 ms | navigate p95 ms | observe p50 ms | session open p50 ms | text chars | rendered | JS text visible |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| native | static | 17.3 | 22.3 | 6.4 | 0.1 | 402 | false | n/a |
| native | redirect | 40.4 | 47.5 | 8.0 | 0.1 | 402 | false | n/a |
| native | js_app | 14.1 | 17.1 | 2.8 | 0.1 | 7 | false | **no** |
| native | large | 107.2 | 119.9 | 58.9 | 0.1 | 8000 | false | n/a |
| devtools | static | 380.2 | 392.8 | 10.4 | 242.5 | 402 | true | n/a |
| devtools | redirect | 404.6 | 577.5 | 12.6 | 264.3 | 402 | true | n/a |
| devtools | js_app | 357.4 | 397.5 | 8.3 | 273.2 | 95 | true | **yes** |
| devtools | large | 428.5 | 6770.4 | 64.7 | 263.2 | 8000 | true | n/a |
| chromium | static | 879.4 | 923.3 | 13.6 | 122.7 | 402 | true | n/a |
| chromium | redirect | 878.1 | 922.4 | 12.1 | 118.5 | 402 | true | n/a |
| chromium | js_app | 852.0 | 884.0 | 7.4 | 107.2 | 95 | true | **yes** |
| chromium | large | 891.2 | 923.1 | 59.0 | 107.2 | 8000 | true | n/a |
| cdp | skipped | - | - | - | - | - | - | - |

Cold first navigate (launch included where applicable): native 945.3 ms,
devtools 424.8 ms, chromium 1507.9 ms.

Honest reading:

- On server-rendered pages the native engine returns the **same text** (402
  chars on `static`) without a browser process, at roughly 1/20 to 1/50 of the
  warm navigate latency. That is the case it is for: search results, docs,
  articles, listings, tables.
- On the `js_app` fixture native returns 7 chars (`loading`) and warns
  `static_shell`; devtools and Chromium both return the 95-char rendered text.
  The native engine executes no JavaScript and must not be used where the page
  scripts its content.
- The devtools arm (WebLens' own engine, no Playwright or Node) rendered the
  same DOM text with warm navigate p50 357-429 ms, about half the Playwright
  Chromium arm's 852-891 ms on this machine. Its `session open` is slower
  (242-273 ms vs 107-123 ms) because each devtools page gets a fresh isolated
  browser context. The `large` p95 of 6770.4 ms is a single outlier run out of
  10 (max 6770.4 vs p50 428.5); tail latency is noisy and is not a claim.
- `text chars` is capped at the default `WEBLENS_BROWSER_MAX_TEXT_CHARS=8000`
  for every engine on `large`, so it is not a throughput score.
- One machine, one loopback origin, no network latency, concurrent local test
  runs, no layout/rendering conformance (no test262/WPT/reftests). These
  absolute numbers are indicative only; this is not comparable to a dedicated
  browser engine's conformance numbers and makes no such claim.

## Scraping-view benchmark: native vs devtools vs Chromium

`benchmarks/scraping_benchmark.py` times the read-only scraping views on three
loopback fixtures through the same governed `BrowserRuntime` and the same
engine arms as the engine benchmark (`native`, `devtools`, `chromium`). Each
view is timed on its own after a separate navigation, every view has
deterministic fixture assertions (hidden nodes skipped, `rowspan` repeated,
`role=presentation` tables skipped, relative links resolved, external links
flagged, 200 extraction records, bounded Markdown) and all checks passed
10/10 in every arm. Adblock is disabled and no model is called (tokens = 0).

```powershell
python benchmarks/scraping_benchmark.py --runs 10 --out benchmarks/results/2026-12-27_scraping_benchmark.json
```

Result: [`benchmarks/results/2026-12-27_scraping_benchmark.json`](../benchmarks/results/2026-12-27_scraping_benchmark.json)
(Windows 11, CPython 3.14.0, Playwright 1.65.3; 10 runs per scenario per
engine, one warm-up session discarded; the machine was shared with other local
runs). Fixtures: a 2045 B article, a 200-card catalog, and a 41,365 B
200-paragraph page.

| engine | scenario | view | p50 ms | p95 ms | nav p50 ms | checks |
| --- | --- | --- | --- | --- | --- | --- |
| native | article | markdown | 19.1 | 25.7 | 36.8 | 10/10 |
| native | article | markdown (main_only) | 18.2 | 26.9 | 36.8 | 10/10 |
| native | article | markdown (selector) | 17.1 | 24.1 | 36.8 | 10/10 |
| native | article | tables JSON | 18.5 | 21.6 | 36.8 | 10/10 |
| native | article | tables CSV | 17.8 | 25.2 | 36.8 | 10/10 |
| native | article | links | 16.9 | 27.6 | 36.8 | 10/10 |
| native | article | metadata | 18.4 | 28.7 | 36.8 | 10/10 |
| native | article | structured_data | 17.9 | 27.9 | 36.8 | 10/10 |
| native | article | tree | 17.4 | 38.2 | 36.8 | 10/10 |
| native | article | forms | 16.1 | 21.3 | 36.8 | 10/10 |
| native | article | html (selector) | 15.2 | 19.7 | 36.8 | 10/10 |
| native | catalog | extract (200 cards) | 216.5 | 235.8 | 298.2 | 10/10 |
| native | large | markdown (capped 20k) | 223.4 | 256.1 | 345.2 | 10/10 |
| devtools | article | markdown | 22.6 | 27.2 | 475.8 | 10/10 |
| devtools | article | tables JSON | 22.6 | 24.7 | 475.8 | 10/10 |
| devtools | article | links | 21.5 | 24.1 | 475.8 | 10/10 |
| devtools | article | metadata | 23.1 | 27.2 | 475.8 | 10/10 |
| devtools | catalog | extract (200 cards) | 249.7 | 264.2 | 624.0 | 10/10 |
| devtools | large | markdown (capped 20k) | 219.3 | 248.9 | 647.9 | 10/10 |
| chromium | article | markdown | 24.5 | 36.6 | 930.2 | 10/10 |
| chromium | article | tables JSON | 23.6 | 26.0 | 930.2 | 10/10 |
| chromium | article | links | 23.3 | 27.1 | 930.2 | 10/10 |
| chromium | article | metadata | 24.5 | 26.4 | 930.2 | 10/10 |
| chromium | catalog | extract (200 cards) | 202.4 | 247.5 | 1032.0 | 10/10 |
| chromium | large | markdown (capped 20k) | 212.8 | 259.6 | 1064.0 | 10/10 |

Cold first navigate (launch included where applicable): native 1651.2 ms,
devtools 448.6 ms, chromium 1059.4 ms. The full 39-row table is in the result
file.

Honest reading:

- View cost is nearly engine-independent (about 15-25 ms on the article,
  210-250 ms for 200-card extraction and for the capped large Markdown): the
  same lxml helpers run on the captured HTML. The engine mostly changes the
  cost of getting that HTML: 36.8 ms navigation on native vs 475.8 ms devtools
  and 930.2 ms Chromium for the article.
- `native` reads server HTML only; `devtools` (WebLens' own CDP client) and
  Chromium produced identical outputs and passed the same checks, so script-
  built DOM is handled by the two browser-backed arms.
- These are fixture assertions on one machine, not an HTML5/CSS conformance
  score and not a comparison against any other product (no other product was
  run). The 20,000-character Markdown cap means the large-page row measures
  bounded rendering, not full-document throughput.

### Optimization pass: document probe and shared parse/selector caches

A second run of the same harness on the same fixtures
(`2026-12-27T16:59Z`, Windows 11, CPython 3.14.0, Playwright 1.65.3, 10 runs
per scenario per engine, warm-up discarded, adblock disabled, tokens = 0;
every arm 10/10 runs ok, every fixture check passed 10/10, output sizes
identical to the baseline) measured the speed-up pass:

- read-only views and `extract` observe the document through a lightweight
  probe (`observe_document`) that skips the readability text and element
  snapshot they never read and defers to the exact full `observe` whenever a
  challenge candidate marker is present, so challenge verdicts are identical;
- snapshot selector generation caches per-parent sibling positions and skips
  non-interactive, non-structural tags (same selectors and elements);
- the native loader reads only `<title>` instead of building a full snapshot;
- parsed documents, CSS-to-XPath translations (pagemeta/markdown/extract),
  native observations and markdown block scoring are cached with bounded
  LRUs, so one lxml parse serves every view of an unchanged document.

| engine | scenario | view | baseline p50 ms | optimized p50 ms | speedup | nav baseline -> optimized ms |
| --- | --- | --- | --- | --- | --- | --- |
| native | article | markdown | 19.1 | 1.2 | 15.9x | 36.8 -> 5.3 |
| native | article | links | 16.9 | 0.7 | 24.1x | 36.8 -> 5.3 |
| native | article | metadata | 18.4 | 1.1 | 16.7x | 36.8 -> 5.3 |
| native | article | tables CSV | 17.8 | 0.9 | 19.8x | 36.8 -> 5.3 |
| native | catalog | extract (200 cards) | 216.5 | 13.8 | 15.7x | 298.2 -> 12.7 |
| native | large | markdown (capped 20k) | 223.4 | 16.4 | 13.6x | 345.2 -> 18.5 |
| devtools | article | markdown | 22.6 | 6.3 | 3.6x | 475.8 -> 368.8 |
| devtools | catalog | extract (200 cards) | 249.7 | 16.3 | 15.3x | 624.0 -> 392.1 |
| devtools | large | markdown (capped 20k) | 219.3 | 20.5 | 10.7x | 647.9 -> 402.8 |
| chromium | article | markdown | 24.5 | 9.9 | 2.5x | 930.2 -> 904.3 |
| chromium | catalog | extract (200 cards) | 202.4 | 18.4 | 11.0x | 1032.0 -> 877.4 |
| chromium | large | markdown (capped 20k) | 212.8 | 22.2 | 9.6x | 1064.0 -> 883.1 |

Cold first navigate: native 1651.2 -> 1455.3 ms, devtools 448.6 -> 383.8 ms,
chromium 1059.4 -> 1017.7 ms. Full 39-row table:
[`benchmarks/results/2026-12-27_scraping_benchmark_optimized.json`](../benchmarks/results/2026-12-27_scraping_benchmark_optimized.json).

Honest reading:

- The two runs are separate wall-clock samples on one Windows machine; the
  baseline was recorded while other local runs shared the machine. Treat the
  multipliers as same-harness before/after on these fixtures, not a guarantee.
- The speed-up combines the whole pass (document probe, selector cache, shared
  parse cache, markdown block cache). The largest gains come from not building
  the readability snapshot for read-only views and from parsing an unchanged
  document once instead of once per view.
- Browser-backed arms still pay a few milliseconds of browser round-trip per
  view, and their navigation (369-904 ms) is dominated by the real browser.
  No other product was run and `native` executes no JavaScript, so this is not
  a claim of being the fastest scraper in general.

## MCP conformance run

`@modelcontextprotocol/conformance` 0.1.16 (active suite) was run against
`uv run weblens serve --http --host 127.0.0.1 --port 8765` on 2026-10-27 with
Node v24.19.0. The suite does not filter scenarios to advertised capabilities.

Result: [`benchmarks/results/2026-10-27_mcp_conformance.json`](../benchmarks/results/2026-10-27_mcp_conformance.json).

| metric | value |
| --- | --- |
| scenarios | 30 |
| checks passed | 9 |
| checks failed | 21 |
| warnings | 1 |
| scenarios fully passed | 8 |
| meaningful core | `server-initialize` 1/1, `ping` 1/1, `tools-list` 1/1, `dns-rebinding-protection` 2/2 |
| transport | Streamable HTTP, stateless |
| runner exit | Windows libuv assertion after results were saved |

The 21 failures are optional logging/completion/resources/prompts/elicitation/
sampling capabilities or the suite's fixture tools, not the four WebLens tools.
`tools-call-simple-text` and `tools-call-error` are not counted as meaningful:
they pass when the server returns an unknown-tool error. See the report for the
full limitation list.

## Reproducibility limits

- Live providers change. A rerun is not expected to match row-for-row.
- Provider HTTP responses are cached with provider-specific TTLs (300-1800 s).
  A repeated search can hit that cache, but full search envelopes are not
  cached, so there is no warm-search p50 claim.
- There is no human relevance judgment or LLM judge. Do not convert these
  metrics into a claim of answer correctness.
- Brave and SearXNG were not measured. Tavily has a separate recorded run; see
  the keyed-provider section.
