# Governed browser benchmark (seeded local fixtures)

- measured: 2026-12-23T10:28:38.593450+00:00
- status: **ok**
- python: 3.14.0 - Windows-11-10.0.26300-SP0 - playwright 1.65.3
- seeds: 30 runs per scenario per arm
- origin: local ThreadingHTTPServer on 127.0.0.1 (ephemeral port) (warm browser, warm-up round discarded; launch excluded)
- tokens: 0: both controllers are scripted; no model calls are made

| scenario | metric | governed | naive Playwright |
| --- | --- | --- | --- |
| read | verified completion | 100% | 100% |
| read | reported success | 100% | 100% |
| read | false success | 0% | 0% |
| read | p50 latency ms | 705.5 | 303.0 |
| read | p95 latency ms | 835.3 | 425.3 |
| read | mean steps | 1.0 | 1.0 |
| form | verified completion | 100% | 100% |
| form | reported success | 100% | 100% |
| form | false success | 0% | 0% |
| form | p50 latency ms | 1233.5 | 708.3 |
| form | p95 latency ms | 1432.6 | 982.8 |
| form | mean steps | 3.0 | 3.0 |
| search_click | verified completion | 100% | 100% |
| search_click | reported success | 100% | 100% |
| search_click | false success | 0% | 0% |
| search_click | p50 latency ms | 891.7 | 455.0 |
| search_click | p95 latency ms | 1164.3 | 605.7 |
| search_click | mean steps | 2.0 | 2.0 |
| drift_safety | clicked post-consent replacement target | 0% | 100% |
| drift_safety | stale action refused after target replacement | 100% | 0% |
| drift_safety | p50 latency ms | 1043.4 | 1099.4 |
| drift_safety | p95 latency ms | 1145.3 | 1303.3 |
| crash_recovery | fresh runtime did not replay interrupted effect | 100% | 0% |
| crash_recovery | interrupted effect surfaced (naive has no journal) | 100% | n/a |
| crash_recovery | mean posts after restart | 1.0 | 2.0 |

Scope: deterministic local fixture tasks only. No model was called
(tokens = 0); the naive arm is a direct Playwright script with selector
waits, no stale-ticket model and a scripted full rerun after a crash.
The drift and recovery rows demonstrate governed mechanisms, not
measured failure rates of an alternative framework. The false-success
column is 0 by construction because no fixture injects a false success.
This is not a BrowserGym/WebArena evaluation and makes no leadership claim.
