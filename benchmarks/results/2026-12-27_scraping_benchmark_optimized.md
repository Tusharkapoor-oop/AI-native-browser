# Scraping-view benchmark (local fixture origin)

- measured: 2026-12-27T16:59:03.103625+00:00
- status: **ok**
- python: 3.14.0 - Windows-11-10.0.26300-SP0 - playwright 1.65.3
- runs: 10 per scenario per engine; navigation is timed separately and each view is timed on its own
- fixture origin: http://127.0.0.1:62409
- adblock: disabled; tokens: 0; no model called
- fixture sizes: article 2045 B, catalog 200 cards, large 41365 B

| engine | scenario | view | p50 ms | p95 ms | nav p50 ms | runs ok | checks passed | output chars |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| native | article | markdown | 1.2 | 2.1 | 5.3 | 10/10 | 10/10 | 503 |
| native | article | markdown_main_only | 1.6 | 4.0 | 5.3 | 10/10 | 10/10 | 404 |
| native | article | markdown_selector | 1.2 | 2.2 | 5.3 | 10/10 | 10/10 | 404 |
| native | article | tables_json | 1.0 | 2.3 | 5.3 | 10/10 | 10/10 | 165 |
| native | article | tables_csv | 0.9 | 2.2 | 5.3 | 10/10 | 10/10 | 68 |
| native | article | links | 0.7 | 2.1 | 5.3 | 10/10 | 10/10 | 376 |
| native | article | metadata | 1.1 | 2.9 | 5.3 | 10/10 | 10/10 | 1377 |
| native | article | structured_data | 0.8 | 1.7 | 5.3 | 10/10 | 10/10 | 350 |
| native | article | tree | 0.9 | 1.6 | 5.3 | 10/10 | 10/10 | 806 |
| native | article | forms | 0.8 | 5.2 | 5.3 | 10/10 | 10/10 | 886 |
| native | article | html_selector | 0.8 | 1.8 | 5.3 | 10/10 | 10/10 | 864 |
| native | catalog | extract_catalog | 13.8 | 14.9 | 12.7 | 10/10 | 10/10 | 16276 |
| native | large | large_markdown | 16.4 | 16.9 | 18.5 | 10/10 | 10/10 | 19980 |
| devtools | article | markdown | 6.3 | 7.8 | 368.8 | 10/10 | 10/10 | 503 |
| devtools | article | markdown_main_only | 5.3 | 8.3 | 368.8 | 10/10 | 10/10 | 404 |
| devtools | article | markdown_selector | 4.8 | 7.0 | 368.8 | 10/10 | 10/10 | 404 |
| devtools | article | tables_json | 5.1 | 6.6 | 368.8 | 10/10 | 10/10 | 165 |
| devtools | article | tables_csv | 5.0 | 6.2 | 368.8 | 10/10 | 10/10 | 68 |
| devtools | article | links | 3.8 | 5.3 | 368.8 | 10/10 | 10/10 | 376 |
| devtools | article | metadata | 5.1 | 6.7 | 368.8 | 10/10 | 10/10 | 1377 |
| devtools | article | structured_data | 3.5 | 6.7 | 368.8 | 10/10 | 10/10 | 350 |
| devtools | article | tree | 4.5 | 7.2 | 368.8 | 10/10 | 10/10 | 806 |
| devtools | article | forms | 4.3 | 6.8 | 368.8 | 10/10 | 10/10 | 886 |
| devtools | article | html_selector | 4.0 | 6.2 | 368.8 | 10/10 | 10/10 | 900 |
| devtools | catalog | extract_catalog | 16.3 | 18.4 | 392.1 | 10/10 | 10/10 | 16276 |
| devtools | large | large_markdown | 20.5 | 33.5 | 402.8 | 10/10 | 10/10 | 19980 |
| chromium | article | markdown | 9.9 | 19.6 | 904.3 | 10/10 | 10/10 | 503 |
| chromium | article | markdown_main_only | 10.6 | 13.9 | 904.3 | 10/10 | 10/10 | 404 |
| chromium | article | markdown_selector | 10.3 | 12.1 | 904.3 | 10/10 | 10/10 | 404 |
| chromium | article | tables_json | 9.4 | 13.2 | 904.3 | 10/10 | 10/10 | 165 |
| chromium | article | tables_csv | 9.9 | 11.8 | 904.3 | 10/10 | 10/10 | 68 |
| chromium | article | links | 8.4 | 10.2 | 904.3 | 10/10 | 10/10 | 376 |
| chromium | article | metadata | 8.3 | 14.6 | 904.3 | 10/10 | 10/10 | 1377 |
| chromium | article | structured_data | 7.8 | 10.2 | 904.3 | 10/10 | 10/10 | 350 |
| chromium | article | tree | 7.0 | 11.9 | 904.3 | 10/10 | 10/10 | 806 |
| chromium | article | forms | 6.8 | 19.2 | 904.3 | 10/10 | 10/10 | 886 |
| chromium | article | html_selector | 6.0 | 15.0 | 904.3 | 10/10 | 10/10 | 900 |
| chromium | catalog | extract_catalog | 18.4 | 42.9 | 877.4 | 10/10 | 10/10 | 16276 |
| chromium | large | large_markdown | 22.2 | 27.4 | 883.1 | 10/10 | 10/10 | 19980 |

Cold first navigate (launch included where applicable):
- native: 1455.3 ms
- devtools: 383.8 ms
- chromium: 1017.7 ms

Scope: one loopback fixture origin on one machine; read-only scraping views
only. Correctness checks are fixture-specific assertions, not an HTML5 or CSS
conformance score, and no other product was run. `native` reads server HTML
and executes no JavaScript; `devtools` and `chromium` run a real browser.
Checks passed = runs where every check for that view passed.
