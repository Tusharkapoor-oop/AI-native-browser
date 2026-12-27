# Engine benchmark (local fixture origin)

- measured: 2026-12-27T09:38:34.628014+00:00
- status: **ok**
- python: 3.14.0 - Windows-11-10.0.26300-SP0 - playwright 1.65.3
- runs: 10 per scenario per engine (warm-up discarded; launch excluded from warm percentiles)
- fixture origin: http://127.0.0.1:59031
- adblock: disabled; tokens: 0; no model called

| engine | scenario | navigate p50 ms | navigate p95 ms | observe p50 ms | session open p50 ms | text chars | rendered | JS text visible |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| native | static | 17.3 | 22.3 | 6.4 | 0.1 | 402 | False | None |
| native | redirect | 40.4 | 47.5 | 8.0 | 0.1 | 402 | False | None |
| native | js_app | 14.1 | 17.1 | 2.8 | 0.1 | 7 | False | False |
| native | large | 107.2 | 119.9 | 58.9 | 0.1 | 8000 | False | None |
| devtools | static | 380.2 | 392.8 | 10.4 | 242.5 | 402 | True | None |
| devtools | redirect | 404.6 | 577.5 | 12.6 | 264.3 | 402 | True | None |
| devtools | js_app | 357.4 | 397.5 | 8.3 | 273.2 | 95 | True | True |
| devtools | large | 428.5 | 6770.4 | 64.7 | 263.2 | 8000 | True | None |
| chromium | static | 879.4 | 923.3 | 13.6 | 122.7 | 402 | True | None |
| chromium | redirect | 878.1 | 922.4 | 12.1 | 118.5 | 402 | True | None |
| chromium | js_app | 852.0 | 884.0 | 7.4 | 107.2 | 95 | True | True |
| chromium | large | 891.2 | 923.1 | 59.0 | 107.2 | 8000 | True | None |
| cdp | n/a | n/a | n/a | n/a | n/a | n/a | n/a | skipped: pass --cdp-url to bench an attached browser |

Cold first navigate (launch included where applicable):
- native: 945.3 ms
- devtools: 424.8 ms
- chromium: 1507.9 ms

Scope: one loopback fixture origin on one machine; read-only navigation and
observation only. This is not a browser-engine conformance score and makes
no layout, scripting or standards claim beyond the four fixtures above.
