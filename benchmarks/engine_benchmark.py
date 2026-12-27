"""Raw engine benchmark: WebLens' own engines vs Playwright Chromium.

Every arm drives the *same* governed ``BrowserRuntime`` (leases, allowlist,
SSRF policy, step budget, redaction) against one local HTTP fixture origin, so
the only variable is the engine behind it:

* ``native`` - WebLens' own static HTTP + lxml engine (``weblens-native``).
  No JavaScript, no Playwright, no browser launch.
* ``devtools`` - WebLens' own live engine (``weblens-devtools``): launches an
  installed Chrome/Chromium/Edge and speaks the DevTools Protocol over a
  stdlib WebSocket. Full JavaScript, no Playwright or Node dependency.
* ``chromium`` - Playwright-launched headless Chromium (the default engine).
* ``cdp`` - optional, only with ``--cdp-url``: attach to an operator-started
  loopback Chrome debugging port.

Four fixtures are read with the same call sequence (open session, navigate,
observe, close):

* ``static`` - a complete server-rendered HTML page (headings, paragraphs,
  table, JSON-LD, form, links).
* ``redirect`` - a 302 chain to the static page.
* ``js_app`` - an app shell whose text is written by an inline script; the
  ``js_rendered_visible`` row shows whether the engine executed it.
* ``large`` - a ~100 KB article page.

This is a local functional + latency comparison of reading a page, not a
browser-engine conformance score (no test262/WPT, no rendering layout checks).
There is no model call. Chromium launch is measured once as
``cold_first_navigate_ms`` and excluded from the warm percentiles by a
discarded warm-up session per arm. Adblock is disabled for both arms so the
comparison is not dominated by filter-list load time.

Run from the ``weblens/`` directory:

    python benchmarks/engine_benchmark.py --runs 10 \\
        --out benchmarks/results/2026-12-27_engine_benchmark.json
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import importlib.metadata
import json
import platform
import statistics
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from weblens.browser.engine import build_browser_adapter
from weblens.browser.readiness import chromium_available, playwright_installed
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings

TENANT = "bench"
HOST = "127.0.0.1"
SCENARIOS: dict[str, str] = {
    "static": "/static",
    "redirect": "/redirect",
    "js_app": "/js-app",
    "large": "/large",
}
JS_MARKER = "Rendered by JavaScript"
LARGE_PARAGRAPHS = 200

_ARTICLE_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<title>Engine benchmark article</title>
<meta name="description" content="Deterministic local fixture page for the engine benchmark.">
<link rel="canonical" href="https://example.com/article">
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Article","headline":"Engine benchmark article"}
</script>
</head><body>
<header><h1>Engine benchmark article</h1></header>
<main>
<p>This page is served from a loopback fixture origin. It contains server-rendered
text, a table, links and a form so every read-only view has something to extract.</p>
<p>The native engine reads this HTML with httpx and lxml without starting a browser.
The Chromium engine renders the same bytes in headless Chromium before reading the DOM.</p>
<table><thead><tr><th>Engine</th><th>JavaScript</th></tr></thead>
<tbody><tr><td>native</td><td>no</td></tr><tr><td>chromium</td><td>yes</td></tr></tbody></table>
<p><a href="/article-2">Second article</a> and <a href="https://example.com/external">an external link</a>.</p>
<form action="/submit" method="post"><label for="q">Query</label>
<input id="q" name="q" type="text"><button type="submit">Search</button></form>
</main>
<footer><p>End of fixture.</p></footer>
</body></html>
"""

_JS_APP_HTML = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>JS render fixture</title></head>
<body>
<div id="app">loading</div>
<script>
document.getElementById('app').textContent = {JS_MARKER!r} +
  '. This paragraph exists only after the engine executes the inline script.';
</script>
</body></html>
"""

_LARGE_HTML = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<title>Large fixture article</title></head><body><h1>Large fixture article</h1>"
    + "".join(
        f"<p>Paragraph {i}: deterministic body text for the large page fixture, "
        "long enough to make the document about one hundred kilobytes.</p>"
        for i in range(LARGE_PARAGRAPHS)
    )
    + "</body></html>"
)

_FIXTURES: dict[str, bytes] = {
    "/static": _ARTICLE_HTML.encode("utf-8"),
    "/js-app": _JS_APP_HTML.encode("utf-8"),
    "/large": _LARGE_HTML.encode("utf-8"),
}


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        path = self.path.split("?", 1)[0]
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/static")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = _FIXTURES.get(path)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "9")
            self.end_headers()
            self.wfile.write(b"not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None, "min": None, "max": None}
    ordered = sorted(values)
    p95_index = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return {
        "p50": round(statistics.median(ordered), 1),
        "p95": round(ordered[p95_index], 1),
        "min": round(ordered[0], 1),
        "max": round(ordered[-1], 1),
    }


def _settings(backend: str, cache_dir: Path, cdp_url: str) -> Settings:
    overrides: dict[str, Any] = {"browser_backend": backend}
    if backend == "cdp":
        overrides["browser_cdp_url"] = cdp_url
    return Settings(
        browser_agent_enabled=True,
        browser_timeout_s=20,
        browser_temp_dir=str(cache_dir / "tmp"),
        allow_private_networks=True,
        cache_enabled=False,
        browser_adblock_enabled=False,
        **overrides,
    )


async def _measure_arm(
    backend: str,
    base: str,
    runs: int,
    cache_dir: Path,
    *,
    cdp_url: str = "",
) -> dict[str, Any]:
    settings = _settings(backend, cache_dir, cdp_url)
    adapter = build_browser_adapter(settings)
    started = time.perf_counter()
    runtime = BrowserRuntime(settings, adapter=adapter)
    init_ms = _ms(started)
    arm: dict[str, Any] = {
        "backend": backend,
        "engine_name": str(getattr(adapter, "name", backend)),
        "capabilities": runtime._adapter_capabilities(),
        "runtime_init_ms": init_ms,
        "cold_first_navigate_ms": None,
        "cold_launch_included": False,
        "scenarios": {},
    }
    try:
        # Cold start: the first navigate pays for any process/browser launch.
        cold = await runtime.create_session(TENANT, [HOST])
        t0 = time.perf_counter()
        await runtime.navigate(TENANT, str(cold["session_id"]), str(cold["lease"]), base + "/static")
        arm["cold_first_navigate_ms"] = _ms(t0)
        arm["cold_launch_included"] = backend in {"chromium", "cdp", "devtools"}
        await runtime.close(TENANT, str(cold["session_id"]), str(cold["lease"]))

        # Warm-up session, discarded from the measured distributions.
        warm = await runtime.create_session(TENANT, [HOST])
        await runtime.navigate(TENANT, str(warm["session_id"]), str(warm["lease"]), base + "/static")
        await runtime.observe(TENANT, str(warm["session_id"]), str(warm["lease"]))
        await runtime.close(TENANT, str(warm["session_id"]), str(warm["lease"]))

        for scenario, path in SCENARIOS.items():
            opens: list[float] = []
            navs: list[float] = []
            obs: list[float] = []
            text_chars: list[int] = []
            element_counts: list[int] = []
            rendered_flags: list[bool] = []
            js_marker_seen: list[bool] = []
            warnings_seen: set[str] = set()
            errors: list[str] = []
            for _ in range(runs):
                try:
                    t_open = time.perf_counter()
                    opened = await runtime.create_session(TENANT, [HOST])
                    opens.append(_ms(t_open))
                    sid, lease = str(opened["session_id"]), str(opened["lease"])
                    try:
                        t_nav = time.perf_counter()
                        navigation = await runtime.navigate(TENANT, sid, lease, base + path)
                        navs.append(_ms(t_nav))
                        t_obs = time.perf_counter()
                        observation = await runtime.observe(TENANT, sid, lease)
                        obs.append(_ms(t_obs))
                    finally:
                        await runtime.close(TENANT, sid, lease)
                    text_chars.append(len(observation.text or ""))
                    element_counts.append(len(observation.elements or []))
                    rendered_flags.append(bool(observation.rendered))
                    js_marker_seen.append(JS_MARKER in (observation.text or ""))
                    warnings_seen.update(str(item) for item in observation.warnings or [])
                    if navigation.challenge:
                        errors.append("unexpected challenge verdict on local fixture")
                except Exception as exc:  # noqa: BLE001 - benchmark records failures
                    errors.append(f"{type(exc).__name__}: {exc}")
            arm["scenarios"][scenario] = {
                "runs": runs,
                "ok_runs": len(navs),
                "session_open_ms": _stats(opens),
                "navigate_ms": _stats(navs),
                "observe_ms": _stats(obs),
                "text_chars_median": int(statistics.median(text_chars)) if text_chars else None,
                "elements_median": int(statistics.median(element_counts)) if element_counts else None,
                "rendered": all(rendered_flags) if rendered_flags else None,
                # Only meaningful for the js_app fixture: did the engine's text
                # contain the string the inline script writes?
                "js_rendered_visible": (all(js_marker_seen) if scenario == "js_app" and js_marker_seen else None),
                "warnings": sorted(warnings_seen),
                "errors": errors[:5],
            }
    finally:
        await runtime.shutdown()
    return arm


def markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Engine benchmark (local fixture origin)",
        "",
        f"- measured: {result.get('measured_at')}",
        f"- status: **{result.get('status')}**",
    ]
    if result.get("reason"):
        lines.append(f"- reason: {result['reason']}")
    if "arms" not in result:
        return "\n".join([*lines, ""])
    env = result["environment"]
    method = result["method"]
    lines.extend(
        [
            f"- python: {env['python']} - {env['platform']} - playwright {env['playwright']}",
            (
                f"- runs: {method['runs']} per scenario per engine "
                "(warm-up discarded; launch excluded from warm percentiles)"
            ),
            f"- fixture origin: {method['origin']}",
            f"- adblock: {method['adblock']}; tokens: 0; no model called",
            "",
            "| engine | scenario | navigate p50 ms | navigate p95 ms | observe p50 ms "
            "| session open p50 ms | text chars | rendered | JS text visible |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for backend, arm in result["arms"].items():
        if arm.get("status") != "ok":
            lines.append(f"| {backend} | n/a | n/a | n/a | n/a | n/a | n/a | n/a | skipped: {arm.get('reason', '')} |")
            continue
        for scenario in SCENARIOS:
            row = arm["scenarios"][scenario]
            lines.append(
                "| {engine} | {scenario} | {np50} | {np95} | {op50} | {sp50} | {chars} | {rendered} | {js} |".format(
                    engine=backend,
                    scenario=scenario,
                    np50=row["navigate_ms"]["p50"],
                    np95=row["navigate_ms"]["p95"],
                    op50=row["observe_ms"]["p50"],
                    sp50=row["session_open_ms"]["p50"],
                    chars=row["text_chars_median"],
                    rendered=row["rendered"],
                    js=row["js_rendered_visible"],
                )
            )
    lines.extend(["", "Cold first navigate (launch included where applicable):"])
    for backend, arm in result["arms"].items():
        if arm.get("status") == "ok":
            lines.append(f"- {backend}: {arm.get('cold_first_navigate_ms')} ms")
    lines.extend(
        [
            "",
            "Scope: one loopback fixture origin on one machine; read-only navigation and",
            "observation only. This is not a browser-engine conformance score and makes",
            "no layout, scripting or standards claim beyond the four fixtures above.",
            "",
        ]
    )
    return "\n".join(lines)


async def measure(runs: int, cache_dir: Path, *, cdp_url: str = "") -> dict[str, Any]:
    handler = _Handler
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)
    arms: dict[str, Any] = {}
    try:
        for backend in ("native", "devtools", "chromium", "cdp"):
            if backend == "devtools":
                from weblens.browser.devtools import find_browser

                if find_browser() is None:
                    arms[backend] = {
                        "status": "skipped",
                        "reason": "no local Chrome, Chromium or Edge binary found",
                    }
                    continue
            if backend == "chromium":
                if not playwright_installed():
                    arms[backend] = {"status": "skipped", "reason": "playwright is not installed"}
                    continue
                if not chromium_available():
                    arms[backend] = {"status": "skipped", "reason": "no Playwright Chromium build found"}
                    continue
            if backend == "cdp":
                if not cdp_url:
                    arms[backend] = {"status": "skipped", "reason": "pass --cdp-url to bench an attached browser"}
                    continue
                if not playwright_installed():
                    arms[backend] = {"status": "skipped", "reason": "playwright is not installed"}
                    continue
            try:
                measured = await _measure_arm(backend, base, runs, cache_dir, cdp_url=cdp_url)
            except Exception as exc:  # noqa: BLE001 - benchmark records failures
                arms[backend] = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
                continue
            arms[backend] = {"status": "ok", **measured}
    finally:
        server.shutdown()
        server.server_close()
    ok = any(arm.get("status") == "ok" for arm in arms.values()) and arms.get("native", {}).get("status") == "ok"
    return {
        "measured_at": datetime.now(UTC).isoformat(),
        "status": "ok" if ok else "error",
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "playwright": _playwright_version(),
            "devtools_executable": _devtools_executable(),
        },
        "method": {
            "runs": runs,
            "origin": base,
            "adblock": "disabled",
            "tokens": 0,
            "fixtures": {"js_app_marker": JS_MARKER, "large_paragraphs": LARGE_PARAGRAPHS},
        },
        "arms": arms,
    }


def _playwright_version() -> str | None:
    try:
        return importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        return None


def _devtools_executable() -> str | None:
    try:
        from weblens.browser.devtools import find_browser

        located = find_browser()
    except Exception:  # noqa: BLE001 - diagnostics only
        return None
    return str(located) if located is not None else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--cdp-url", default="")
    parser.add_argument("--out", default="benchmarks/results/engine_benchmark.json")
    parser.add_argument("--cache-dir", default="benchmarks/.cache_engine_benchmark")
    args = parser.parse_args()
    try:
        result = asyncio.run(measure(max(1, args.runs), Path(args.cache_dir), cdp_url=args.cdp_url))
    except Exception as exc:  # noqa: BLE001 - benchmark reports failures
        result = {
            "measured_at": datetime.now(UTC).isoformat(),
            "status": "error",
            "reason": f"{type(exc).__name__}: {exc}",
        }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    out_path.with_suffix(".md").write_text(markdown(result), encoding="utf-8")
    print(markdown(result))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
