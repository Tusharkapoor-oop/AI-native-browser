# Scraping-view benchmark (local fixture origin)

- measured: 2026-12-27T13:48:19.599259+00:00
- status: **ok**
- python: 3.14.0 - Windows-11-10.0.26300-SP0 - playwright 1.65.3
- runs: 10 per scenario per engine; navigation is timed separately and each view is timed on its own
- fixture origin: http://127.0.0.1:56913
- adblock: disabled; tokens: 0; no model called
- fixture sizes: article 2045 B, catalog 200 cards, large 41365 B

| engine | scenario | view | p50 ms | p95 ms | nav p50 ms | runs ok | checks passed | output chars |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| native | article | markdown | 19.1 | 25.7 | 36.8 | 10/10 | 10/10 | 503 |
| native | article | markdown_main_only | 18.2 | 26.9 | 36.8 | 10/10 | 10/10 | 404 |
| native | article | markdown_selector | 17.1 | 24.1 | 36.8 | 10/10 | 10/10 | 404 |
| native | article | tables_json | 18.5 | 21.6 | 36.8 | 10/10 | 10/10 | 165 |
| native | article | tables_csv | 17.8 | 25.2 | 36.8 | 10/10 | 10/10 | 68 |
| native | article | links | 16.9 | 27.6 | 36.8 | 10/10 | 10/10 | 376 |
| native | article | metadata | 18.4 | 28.7 | 36.8 | 10/10 | 10/10 | 1377 |
| native | article | structured_data | 17.9 | 27.9 | 36.8 | 10/10 | 10/10 | 350 |
| native | article | tree | 17.4 | 38.2 | 36.8 | 10/10 | 10/10 | 806 |
| native | article | forms | 16.1 | 21.3 | 36.8 | 10/10 | 10/10 | 886 |
| native | article | html_selector | 15.2 | 19.7 | 36.8 | 10/10 | 10/10 | 864 |
| native | catalog | extract_catalog | 216.5 | 235.8 | 298.2 | 10/10 | 10/10 | 16276 |
| native | large | large_markdown | 223.4 | 256.1 | 345.2 | 10/10 | 10/10 | 19980 |
| devtools | article | markdown | 22.6 | 27.2 | 475.8 | 10/10 | 10/10 | 503 |
| devtools | article | markdown_main_only | 24.1 | 26.6 | 475.8 | 10/10 | 10/10 | 404 |
| devtools | article | markdown_selector | 22.4 | 31.7 | 475.8 | 10/10 | 10/10 | 404 |
| devtools | article | tables_json | 22.6 | 24.7 | 475.8 | 10/10 | 10/10 | 165 |
| devtools | article | tables_csv | 22.3 | 25.1 | 475.8 | 10/10 | 10/10 | 68 |
| devtools | article | links | 21.5 | 24.1 | 475.8 | 10/10 | 10/10 | 376 |
| devtools | article | metadata | 23.1 | 27.2 | 475.8 | 10/10 | 10/10 | 1377 |
| devtools | article | structured_data | 21.5 | 26.1 | 475.8 | 10/10 | 10/10 | 350 |
| devtools | article | tree | 22.2 | 28.2 | 475.8 | 10/10 | 10/10 | 806 |
| devtools | article | forms | 21.9 | 24.0 | 475.8 | 10/10 | 10/10 | 886 |
| devtools | article | html_selector | 22.2 | 34.1 | 475.8 | 10/10 | 10/10 | 900 |
| devtools | catalog | extract_catalog | 249.7 | 264.2 | 624.0 | 10/10 | 10/10 | 16276 |
| devtools | large | large_markdown | 219.3 | 248.9 | 647.9 | 10/10 | 10/10 | 19980 |
| chromium | article | markdown | 24.5 | 36.6 | 930.2 | 10/10 | 10/10 | 503 |
| chromium | article | markdown_main_only | 25.0 | 33.9 | 930.2 | 10/10 | 10/10 | 404 |
| chromium | article | markdown_selector | 24.5 | 27.4 | 930.2 | 10/10 | 10/10 | 404 |
| chromium | article | tables_json | 23.6 | 26.0 | 930.2 | 10/10 | 10/10 | 165 |
| chromium | article | tables_csv | 23.9 | 27.2 | 930.2 | 10/10 | 10/10 | 68 |
| chromium | article | links | 23.3 | 27.1 | 930.2 | 10/10 | 10/10 | 376 |
| chromium | article | metadata | 24.5 | 26.4 | 930.2 | 10/10 | 10/10 | 1377 |
| chromium | article | structured_data | 23.6 | 25.7 | 930.2 | 10/10 | 10/10 | 350 |
| chromium | article | tree | 24.3 | 94.5 | 930.2 | 10/10 | 10/10 | 806 |
| chromium | article | forms | 23.1 | 38.6 | 930.2 | 10/10 | 10/10 | 886 |
| chromium | article | html_selector | 22.6 | 30.9 | 930.2 | 10/10 | 10/10 | 900 |
| chromium | catalog | extract_catalog | 202.4 | 247.5 | 1032.0 | 10/10 | 10/10 | 16276 |
| chromium | large | large_markdown | 212.8 | 259.6 | 1064.0 | 10/10 | 10/10 | 19980 |

Cold first navigate (launch included where applicable):
- native: 1651.2 ms
- devtools: 448.6 ms
- chromium: 1059.4 ms

Scope: one loopback fixture origin on one machine; read-only scraping views
only. Correctness checks are fixture-specific assertions, not an HTML5 or CSS
conformance score, and no other product was run. `native` reads server HTML
and executes no JavaScript; `devtools` and `chromium` run a real browser.
Checks passed = runs where every check for that view passed.
