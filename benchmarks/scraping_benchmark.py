"""Scraping-view benchmark: WebLens' governed scraping views on local fixtures.

Every arm drives the same governed ``BrowserRuntime`` (leases, allowlist, SSRF
policy, step budget, redaction, challenge checks) against one loopback HTTP
fixture origin and times the read-only scraping views:

* ``markdown`` - default, ``main_only`` and CSS-selector scoped;
* ``tables`` - JSON with rowspan/colspan expansion, and CSV;
* ``links``, ``metadata``, ``structured_data`` (JSON-LD), ``tree``, ``forms``;
* ``html`` scoped to a CSS selector;
* ``extract`` - a nested mapping schema over 200 product cards;
* ``markdown`` over a ~41 KB multi-section article page (200 paragraphs).

Every view carries deterministic correctness checks (content present, hidden
nodes skipped, layout tables skipped, spans expanded, relative URLs resolved,
record counts) so an engine cannot score better by returning less.

Engines: ``native`` (WebLens' static HTTP + lxml reader, no JavaScript),
``devtools`` (WebLens' own live CDP client, no Playwright or Node) and
``chromium`` (Playwright, when installed and available).

This is a functional + latency measurement on one machine and local fixtures,
not a comparison against another product and not an HTML/CSS conformance
score. No model is called and no token is counted.

Run from the ``weblens/`` directory:

    python benchmarks/scraping_benchmark.py --runs 10 \\
        --out benchmarks/results/2026-12-27_scraping_benchmark.json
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
from typing import Any, Literal, cast

from weblens.browser.engine import build_browser_adapter
from weblens.browser.readiness import chromium_available, playwright_installed
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings

TENANT = "bench"
HOST = "127.0.0.1"
CATALOG_ITEMS = 200
LARGE_PARAGRAPHS = 200
ARTICLE_TITLE = "Scraping fixture article - WebLens"
CATALOG_SCHEMA: dict[str, Any] = {
    "container": "li.product",
    "multiple": True,
    "limit": CATALOG_ITEMS,
    "fields": [
        {"name": "name", "selector": "a"},
        {"name": "href", "selector": "a", "attr": "href", "absolute": True},
        {"name": "price", "selector": ".price", "type": "number"},
    ],
}

_ARTICLE_HTML = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{ARTICLE_TITLE}</title>
<meta name="description" content="Deterministic fixture for scraping-view benchmarks.">
<meta name="author" content="Fixture Author">
<meta property="og:title" content="Scraping fixture article">
<meta property="og:type" content="article">
<meta property="article:published_time" content="2026-12-01T10:00:00Z">
<link rel="canonical" href="/article">
<link rel="icon" href="/favicon.ico" type="image/x-icon">
<link rel="alternate" type="application/rss+xml" title="Fixture feed" href="/feed.xml">
<script type="application/ld+json">
{{"@context": "https://schema.org", "@type": "Article",
  "headline": "Scraping fixture article", "author": {{"@type": "Person", "name": "Fixture Author"}}}}
</script>
</head>
<body>
<nav>NAV_ONLY <a href="/home">Home</a> <a href="/docs">Docs</a></nav>
<main>
<article class="article-body" itemscope itemtype="https://schema.org/Product">
<h1>Scraping fixture article</h1>
<p>First paragraph with <strong>bold</strong> text and a <a href="/relative/path">relative link</a>.</p>
<p style="display:none">HIDDEN_STYLE_TEXT</p>
<p hidden>HIDDEN_ATTR_TEXT</p>
<ul><li>Alpha item</li><li>Beta item</li></ul>
<img src="/img/photo.png" alt="Fixture photo">
<table>
<caption>Quarterly results</caption>
<tr><th>Quarter</th><th>Revenue</th><th>Note</th></tr>
<tr><td>Q1</td><td>120</td><td rowspan="2">merged, cell</td></tr>
<tr><td>Q2</td><td>140</td></tr>
</table>
<table role="presentation"><tr><td>layout cell</td></tr></table>
<pre><code>print("hello")</code></pre>
<span itemprop="name">Widget Pro</span>
<span itemprop="price" content="49.5">$49.50</span>
<a href="https://external.example.org/ref">External ref</a>
</article>
<form action="/submit" method="post">
<label for="email">Email</label><input id="email" name="email" type="email">
<select name="plan"><option value="free">Free</option></select>
<textarea name="note"></textarea><button type="submit">Send</button>
</form>
</main>
</body></html>
"""


def _catalog_html() -> str:
    cards = "".join(
        f'<li class="product"><a href="/p/{i}">Product {i}</a><span class="price">${i * 10}.99</span></li>'
        for i in range(1, CATALOG_ITEMS + 1)
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        "<title>Catalog fixture</title></head><body>"
        f'<div class="catalog"><h1>Catalog</h1><ul>{cards}</ul></div>'
        "</body></html>"
    )


def _large_html() -> str:
    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        "<title>Large fixture article</title></head><body><main>"
        '<article class="article-body"><h1>Large fixture article</h1>'
    ]
    for i in range(LARGE_PARAGRAPHS):
        parts.append(
            f"<h2>Section {i}</h2><p>Paragraph {i}: deterministic body text for the large "
            f'page fixture with a <a href="/ref/{i}">reference link {i}</a> and enough '
            "words to make the document about one hundred kilobytes.</p>"
        )
    parts.append("</article></main></body></html>")
    return "".join(parts)


_CATALOG_HTML = _catalog_html()
_LARGE_HTML = _large_html()
_FIXTURES: dict[str, bytes] = {
    "/article": _ARTICLE_HTML.encode("utf-8"),
    "/catalog": _CATALOG_HTML.encode("utf-8"),
    "/large": _LARGE_HTML.encode("utf-8"),
}


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        path = self.path.split("?", 1)[0]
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

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib parameter name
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


def check_markdown(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    text = str(payload.get("markdown") or "")
    return [
        ("heading", "# Scraping fixture article" in text),
        ("link_resolved", f"{base}/relative/path" in text),
        ("image_alt", "![Fixture photo]" in text),
        ("list_items", "Alpha item" in text and "Beta item" in text),
        ("table_cells", "Quarter" in text and "|" in text),
        ("hidden_style_skipped", "HIDDEN_STYLE_TEXT" not in text),
        ("hidden_attr_skipped", "HIDDEN_ATTR_TEXT" not in text),
    ]


def check_markdown_main_only(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    text = str(payload.get("markdown") or "")
    return [
        ("article_kept", "Alpha item" in text),
        ("nav_dropped", "NAV_ONLY" not in text),
        ("hidden_skipped", "HIDDEN_STYLE_TEXT" not in text and "HIDDEN_ATTR_TEXT" not in text),
    ]


def check_markdown_selector(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    text = str(payload.get("markdown") or "")
    return [
        ("scoped_content", "First paragraph" in text),
        ("nav_excluded", "NAV_ONLY" not in text),
        ("form_excluded", "Email" not in text),
    ]


def check_tables_json(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    tables = payload.get("tables") or []
    first = tables[0] if tables else {}
    rows = first.get("rows") or []
    return [
        ("one_real_table", payload.get("count") == 1 and len(tables) == 1),
        ("caption", first.get("caption") == "Quarterly results"),
        ("headers", first.get("headers") == ["Quarter", "Revenue", "Note"]),
        ("rowspan_expanded", len(rows) == 2 and rows[0][2] == "merged, cell" and rows[1][2] == "merged, cell"),
        ("layout_table_skipped", "layout cell" not in json.dumps(tables)),
    ]


def check_tables_csv(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    text = str(payload.get("csv") or "")
    return [
        ("header_row", "Quarter,Revenue,Note" in text),
        ("comma_quoted", '"merged, cell"' in text),
        ("layout_table_skipped", "layout cell" not in text),
    ]


def check_links(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    links = payload.get("links") or []
    hrefs = [str(link.get("href") or "") for link in links if isinstance(link, dict)]
    return [
        ("count", int(payload.get("count") or 0) >= 4 and len(links) >= 4),
        ("absolute", all(href.startswith("http://") or href.startswith("https://") for href in hrefs)),
        ("relative_resolved_internal", any(href == f"{base}/relative/path" for href in hrefs)),
        (
            "external_flagged",
            any(
                isinstance(link, dict)
                and link.get("href") == "https://external.example.org/ref"
                and link.get("internal") is False
                for link in links
            ),
        ),
        ("not_truncated", payload.get("truncated") is False),
    ]


def check_metadata(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    icons = payload.get("icons") or []
    feeds = payload.get("feeds") or []
    microdata = payload.get("microdata") or []
    headings = payload.get("headings") or []
    counts = payload.get("counts") or {}
    return [
        ("title", payload.get("title") == ARTICLE_TITLE),
        ("description", "Deterministic fixture" in str(payload.get("description") or "")),
        ("canonical", str(payload.get("canonical") or "").endswith("/article")),
        ("icon", bool(icons) and any("favicon.ico" in str(icon.get("href") or "") for icon in icons)),
        ("feed", bool(feeds) and any("feed.xml" in str(feed.get("href") or "") for feed in feeds)),
        ("og", (payload.get("og") or {}).get("title") == "Scraping fixture article"),
        ("json_ld", bool(payload.get("json_ld"))),
        ("microdata", "Widget Pro" in json.dumps(microdata)),
        ("published", "2026-12-01" in str(payload.get("published") or "")),
        ("author", payload.get("author") == "Fixture Author"),
        ("headings", any(h.get("level") == 1 and h.get("text") == "Scraping fixture article" for h in headings)),
        ("counts", counts.get("links") == 4 and counts.get("forms") == 1),
    ]


def check_structured_data(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    items = payload.get("items") or []
    first = items[0] if items and isinstance(items[0], dict) else {}
    return [
        ("count", int(payload.get("count") or 0) >= 1),
        ("type", first.get("@type") == "Article"),
        ("headline", first.get("headline") == "Scraping fixture article"),
    ]


def check_tree(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    headings = payload.get("headings") or []
    return [
        ("outline", bool(payload.get("outline"))),
        ("h1", any(h.get("level") == 1 for h in headings if isinstance(h, dict))),
    ]


def check_forms(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    forms = payload.get("forms") or []
    fields = forms[0].get("fields") if forms else []
    names = [field.get("name") for field in fields or [] if isinstance(field, dict)]
    return [
        ("count", payload.get("count") == 1 and len(forms) == 1),
        ("action", str(forms[0].get("action") or "").endswith("/submit") if forms else False),
        ("email_field", "email" in names and "plan" in names and "note" in names),
        ("label", any(f.get("label") == "Email" for f in fields or [] if isinstance(f, dict))),
    ]


def check_html_selector(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    text = str(payload.get("html") or "")
    return [
        ("scoped", "<article" in text and "</article>" in text),
        ("nav_excluded", "NAV_ONLY" not in text),
        (
            "bounded",
            bool(payload.get("truncated")) or int(payload.get("source_chars") or 0) > int(payload.get("chars") or 0),
        ),
    ]


def check_extract_catalog(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    records = payload.get("records") or []
    first = records[0] if records and isinstance(records[0], dict) else {}
    last = records[-1] if records and isinstance(records[-1], dict) else {}
    return [
        ("record_count", len(records) == CATALOG_ITEMS and payload.get("count") == CATALOG_ITEMS),
        ("first_name", first.get("name") == "Product 1"),
        ("first_href", first.get("href") == f"{base}/p/1"),
        ("first_price", first.get("price") == 10.99),
        ("last_price", last.get("price") == CATALOG_ITEMS * 10 + 0.99),
    ]


def check_large_markdown(payload: dict[str, Any], base: str) -> list[tuple[str, bool]]:
    text = str(payload.get("markdown") or "")
    return [
        ("heading", "# Large fixture article" in text),
        ("first_paragraph", "Paragraph 0:" in text),
        ("bounded_output", 0 < len(text) <= 20_000),
        ("link_resolved", "/ref/0" in text),
    ]


ARTICLE_VIEWS = (
    "markdown",
    "markdown_main_only",
    "markdown_selector",
    "tables_json",
    "tables_csv",
    "links",
    "metadata",
    "structured_data",
    "tree",
    "forms",
    "html_selector",
)
VIEW_CHECKS = {
    "markdown": check_markdown,
    "markdown_main_only": check_markdown_main_only,
    "markdown_selector": check_markdown_selector,
    "tables_json": check_tables_json,
    "tables_csv": check_tables_csv,
    "links": check_links,
    "metadata": check_metadata,
    "structured_data": check_structured_data,
    "tree": check_tree,
    "forms": check_forms,
    "html_selector": check_html_selector,
    "extract_catalog": check_extract_catalog,
    "large_markdown": check_large_markdown,
}


async def _call_view(
    runtime: BrowserRuntime,
    view: str,
    sid: str,
    lease: str,
) -> dict[str, Any]:
    if view == "markdown":
        return await runtime.markdown(TENANT, sid, lease)
    if view == "markdown_main_only":
        return await runtime.markdown(TENANT, sid, lease, main_only=True)
    if view == "markdown_selector":
        return await runtime.markdown(TENANT, sid, lease, selector="article.article-body")
    if view == "tables_json":
        return await runtime.tables(TENANT, sid, lease)
    if view == "tables_csv":
        return await runtime.tables(TENANT, sid, lease, format="csv")
    if view == "links":
        return await runtime.links(TENANT, sid, lease)
    if view == "metadata":
        return await runtime.metadata(TENANT, sid, lease)
    if view == "structured_data":
        return await runtime.structured_data(TENANT, sid, lease)
    if view == "tree":
        return await runtime.tree(TENANT, sid, lease)
    if view == "forms":
        return await runtime.forms(TENANT, sid, lease)
    if view == "html_selector":
        return await runtime.html(TENANT, sid, lease, selector="article.article-body")
    if view == "extract_catalog":
        return await runtime.extract(TENANT, sid, lease, CATALOG_SCHEMA)
    if view == "large_markdown":
        return await runtime.markdown(TENANT, sid, lease)
    raise ValueError(f"unknown view: {view}")


def _output_chars(view: str, payload: dict[str, Any]) -> int:
    if view.startswith("markdown") or view == "large_markdown":
        return len(str(payload.get("markdown") or ""))
    if view == "tables_json":
        return len(json.dumps(payload.get("tables") or []))
    if view == "tables_csv":
        return len(str(payload.get("csv") or ""))
    if view == "links":
        return len(json.dumps(payload.get("links") or []))
    if view == "html_selector":
        return len(str(payload.get("html") or ""))
    if view == "extract_catalog":
        return len(json.dumps(payload.get("records") or []))
    return len(json.dumps(payload, default=str))


Backend = Literal["native", "devtools", "chromium"]


def _settings(backend: Backend, cache_dir: Path) -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_backend=backend,
        browser_timeout_s=20,
        browser_temp_dir=str(cache_dir / "tmp"),
        allow_private_networks=True,
        cache_enabled=False,
        browser_adblock_enabled=False,
    )


def _record(
    bucket: dict[str, Any],
    view: str,
    elapsed_ms: float,
    payload: dict[str, Any],
    checks: list[tuple[str, bool]],
) -> None:
    entry = bucket.setdefault(
        view,
        {
            "ms": [],
            "runs": 0,
            "ok_runs": 0,
            "checks_total": len(checks),
            "failed_checks": set(),
            "chars": [],
            "errors": [],
        },
    )
    entry["ms"].append(elapsed_ms)
    entry["runs"] += 1
    entry["chars"].append(_output_chars(view, payload))
    failed = [name for name, passed in checks if not passed]
    if failed:
        entry["failed_checks"].update(failed)
    else:
        entry["ok_runs"] += 1


async def _measure_arm(backend: Backend, base: str, runs: int, cache_dir: Path) -> dict[str, Any]:
    settings = _settings(backend, cache_dir)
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
        "scenarios": {},
    }
    try:
        # Cold start: the first navigate pays for any process or browser launch.
        cold = await runtime.create_session(TENANT, [HOST])
        t0 = time.perf_counter()
        await runtime.navigate(TENANT, str(cold["session_id"]), str(cold["lease"]), base + "/article")
        arm["cold_first_navigate_ms"] = _ms(t0)
        await runtime.close(TENANT, str(cold["session_id"]), str(cold["lease"]))

        # Warm-up session, discarded from the measured distributions.
        warm = await runtime.create_session(TENANT, [HOST])
        await runtime.navigate(TENANT, str(warm["session_id"]), str(warm["lease"]), base + "/article")
        await runtime.markdown(TENANT, str(warm["session_id"]), str(warm["lease"]))
        await runtime.close(TENANT, str(warm["session_id"]), str(warm["lease"]))

        plan = (
            ("article", "/article", ARTICLE_VIEWS),
            ("catalog", "/catalog", ("extract_catalog",)),
            ("large", "/large", ("large_markdown",)),
        )
        for scenario, path, views in plan:
            navs: list[float] = []
            buckets: dict[str, Any] = {}
            for _ in range(runs):
                opened = await runtime.create_session(TENANT, [HOST])
                sid, lease = str(opened["session_id"]), str(opened["lease"])
                try:
                    t_nav = time.perf_counter()
                    await runtime.navigate(TENANT, sid, lease, base + path)
                    navs.append(_ms(t_nav))
                    for view in views:
                        try:
                            t_view = time.perf_counter()
                            payload = await _call_view(runtime, view, sid, lease)
                            elapsed = _ms(t_view)
                            checks = VIEW_CHECKS[view](payload, base)
                            _record(buckets, view, elapsed, payload, checks)
                            if payload.get("status") not in {"ok", None}:
                                buckets[view]["errors"].append(f"status={payload.get('status')}")
                        except Exception as exc:  # noqa: BLE001 - benchmark records failures
                            bucket = buckets.setdefault(
                                view,
                                {
                                    "ms": [],
                                    "runs": 0,
                                    "ok_runs": 0,
                                    "checks_total": 0,
                                    "failed_checks": set(),
                                    "chars": [],
                                    "errors": [],
                                },
                            )
                            bucket["runs"] += 1
                            bucket["errors"].append(f"{type(exc).__name__}: {exc}")
                finally:
                    await runtime.close(TENANT, sid, lease)
            arm["scenarios"][scenario] = {
                "path": path,
                "navigate_ms": _stats(navs),
                "views": {
                    view: {
                        "ms": _stats(bucket["ms"]),
                        "runs": bucket["runs"],
                        "ok_runs": bucket["ok_runs"],
                        "checks_total": bucket["checks_total"],
                        "failed_checks": sorted(bucket["failed_checks"]),
                        "output_chars_median": int(statistics.median(bucket["chars"])) if bucket["chars"] else None,
                        "errors": bucket["errors"][:5],
                    }
                    for view, bucket in buckets.items()
                },
            }
    finally:
        await runtime.shutdown()
    return arm


def markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Scraping-view benchmark (local fixture origin)",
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
                f"- runs: {method['runs']} per scenario per engine; navigation is timed "
                "separately and each view is timed on its own"
            ),
            f"- fixture origin: {method['origin']}",
            f"- adblock: {method['adblock']}; tokens: 0; no model called",
            f"- fixture sizes: article {method['fixtures']['article_bytes']} B, "
            f"catalog {method['fixtures']['catalog_items']} cards, "
            f"large {method['fixtures']['large_bytes']} B",
            "",
            "| engine | scenario | view | p50 ms | p95 ms | nav p50 ms | runs ok | checks passed | output chars |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    failures: list[str] = []
    for backend, arm in result["arms"].items():
        if arm.get("status") != "ok":
            lines.append(f"| {backend} | n/a | n/a | n/a | n/a | n/a | n/a | n/a | skipped: {arm.get('reason', '')} |")
            continue
        for scenario, data in arm["scenarios"].items():
            nav_p50 = data["navigate_ms"]["p50"]
            for view, row in data["views"].items():
                checks = f"{row['ok_runs']}/{row['runs']}"
                if row["failed_checks"]:
                    checks += " (" + ", ".join(row["failed_checks"]) + ")"
                    failures.append(f"{backend}/{scenario}/{view}: {', '.join(row['failed_checks'])}")
                if row["errors"]:
                    failures.append(f"{backend}/{scenario}/{view}: {'; '.join(row['errors'][:2])}")
                lines.append(
                    f"| {backend} | {scenario} | {view} | {row['ms']['p50']} | {row['ms']['p95']} | "
                    f"{nav_p50} | {row['ok_runs']}/{row['runs']} | {checks} | {row['output_chars_median']} |"
                )
    lines.extend(["", "Cold first navigate (launch included where applicable):"])
    for backend, arm in result["arms"].items():
        if arm.get("status") == "ok":
            lines.append(f"- {backend}: {arm.get('cold_first_navigate_ms')} ms")
    if failures:
        lines.extend(["", "Failures:", *[f"- {item}" for item in failures]])
    lines.extend(
        [
            "",
            "Scope: one loopback fixture origin on one machine; read-only scraping views",
            "only. Correctness checks are fixture-specific assertions, not an HTML5 or CSS",
            "conformance score, and no other product was run. `native` reads server HTML",
            "and executes no JavaScript; `devtools` and `chromium` run a real browser.",
            "Checks passed = runs where every check for that view passed.",
            "",
        ]
    )
    return "\n".join(lines)


async def measure(
    runs: int, cache_dir: Path, backends: tuple[str, ...] = ("native", "devtools", "chromium")
) -> dict[str, Any]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)
    arms: dict[str, Any] = {}
    try:
        for raw in backends:
            if raw not in ("native", "devtools", "chromium"):
                arms[raw] = {"status": "skipped", "reason": "unknown engine name"}
                continue
            backend = cast(Backend, raw)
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
            try:
                measured = await _measure_arm(backend, base, runs, cache_dir)
            except Exception as exc:  # noqa: BLE001 - benchmark records failures
                arms[backend] = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
                continue
            arms[backend] = {"status": "ok", **measured}
    finally:
        server.shutdown()
        server.server_close()
    ok = arms.get("native", {}).get("status") == "ok"
    failed = False
    for arm in arms.values():
        if arm.get("status") != "ok":
            continue
        for data in arm.get("scenarios", {}).values():
            for row in data.get("views", {}).values():
                if row.get("failed_checks") or row.get("errors") or row.get("ok_runs") != row.get("runs"):
                    failed = True
    return {
        "measured_at": datetime.now(UTC).isoformat(),
        "status": "ok" if ok and not failed else "error",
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
            "fixtures": {
                "article_bytes": len(_ARTICLE_HTML.encode("utf-8")),
                "catalog_items": CATALOG_ITEMS,
                "large_bytes": len(_LARGE_HTML.encode("utf-8")),
                "large_paragraphs": LARGE_PARAGRAPHS,
            },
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
    parser.add_argument("--out", default="benchmarks/results/scraping_benchmark.json")
    parser.add_argument("--cache-dir", default="benchmarks/.cache_scraping_benchmark")
    parser.add_argument(
        "--backends",
        default="native,devtools,chromium",
        help="comma-separated engines to run: native,devtools,chromium",
    )
    args = parser.parse_args()
    backends = tuple(item.strip() for item in args.backends.split(",") if item.strip())
    try:
        result = asyncio.run(measure(max(1, args.runs), Path(args.cache_dir), backends))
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
