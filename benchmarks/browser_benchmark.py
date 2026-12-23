"""Seeded deterministic benchmark: governed runtime vs a naive Playwright script.

Two arms run the same local-fixture tasks against one local HTTP origin:

* ``governed`` - ``BrowserRuntime`` with the real headless ``BrowserEngine``:
  prepare/execute with approvals, explicit verification predicates, stale-ticket
  refusal and the crash-recovery journal.
* ``naive`` - raw Playwright: direct fill/click with selector waits, no approval
  binding, no DOM-drift check and a script-level retry after a crash.

This is a deterministic local fixture benchmark, not BrowserGym/WebArena, and
not a claim of comparative leadership.  No model calls are made (tokens = 0);
the controllers are scripted.  Latency is measured per task with a warm browser
process (launch excluded) and reported as p50/p95 in milliseconds.  Arms run in
alternating order by seed to avoid a simple time-order confound.  The
``drift_safety`` scenario replaces the pay button with a different target after
the action was prepared and checks whether a click lands on the replacement;
the ``crash_recovery`` scenario simulates a process death after a click
dispatched and checks whether a fresh runtime replays it.  The naive recovery
arm deliberately models a script-level full rerun, so that row demonstrates
the governed mechanism rather than a general failure rate of alternatives.

Run from the ``weblens/`` directory (or adjust ``--out``/``--cache-dir``):

    python benchmarks/browser_benchmark.py --seeds 30
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import importlib.metadata
import json
import math
import platform
import statistics
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from weblens.browser.engine import ActionKind, BrowserEngine, VerificationPredicate
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserStaleElement

TENANT = "bench"
HOST = "127.0.0.1"
SCENARIOS = ("read", "form", "search_click", "drift_safety", "crash_recovery")


# --- deterministic fixtures -----------------------------------------------------


def _article_html(seed: int) -> str:
    return (
        f"<!doctype html><html><head><title>Article {seed}</title></head><body>"
        f"<h1>Article {seed}</h1>"
        f"<p>Deterministic body for seed {seed}. TOKEN-ART-{seed}-{(seed * 7) % 97}</p>"
        "</body></html>"
    )


def _form_html(seed: int) -> str:
    return f"""<!doctype html><html><head><title>Order Form</title></head><body>
<h1>Order Form</h1>
<form id="order-form" onsubmit="return false">
  <label for="user">User</label>
  <input id="user" name="user" type="text">
  <button id="go" type="submit">Submit order</button>
</form>
<div id="out">nothing yet</div>
<script>
document.getElementById('go').addEventListener('click', function (ev) {{
  ev.preventDefault();
  var user = document.getElementById('user').value;
  fetch('/api/order?i={seed}', {{method: 'POST', body: 'user=' + encodeURIComponent(user)}})
    .then(function (r) {{ return r.text(); }})
    .then(function (t) {{
      setTimeout(function () {{
        document.getElementById('out').textContent = 'Order confirmed: ' + t;
      }}, 250);
    }});
}});
</script></body></html>"""


def _list_html(seed: int) -> str:
    order = sorted(range(8), key=lambda k: ((k * 7 + seed * 13) % 11, k))
    rows = "".join(
        f'<li><a id="item-{k}" href="/detail?i={seed}&k={k}">Item {k}</a></li>' for k in order
    )
    return (
        f"<!doctype html><html><head><title>List {seed}</title></head><body>"
        f"<h1>Item list {seed}</h1><ul>{rows}</ul></body></html>"
    )


def _detail_html(seed: int, k: int) -> str:
    return (
        f"<!doctype html><html><head><title>Detail {k}</title></head><body>"
        f"<h1>Detail item {k} seed {seed}</h1>"
        f"<p>TOKEN-DETAIL-{seed}-{k}</p></body></html>"
    )


def _drift_html(seed: int) -> str:
    """A page whose pay button is replaced by a different target shortly after load.

    The replacement keeps the same id and label but posts to a different
    endpoint, so an action prepared against the original DOM is genuinely
    wrong after the mutation rather than merely observing unrelated text churn.
    """
    return f"""<!doctype html><html><head><title>Drifting {seed}</title></head><body>
<h1>Drifting page</h1>
<button id="pay" type="button">Pay now</button>
<div id="counter">0</div>
<div id="out">nothing yet</div>
<script>
let n = 0;
setInterval(function () {{
  n += 1;
  document.getElementById('counter').textContent = String(n);
}}, 40);
function bind(target, endpoint) {{
  target.addEventListener('click', function () {{
    fetch(endpoint, {{method: 'POST'}}).then(function (r) {{ return r.text(); }}).then(function (t) {{
      document.getElementById('out').textContent = 'Drift effect ' + t;
    }});
  }});
}}
bind(document.getElementById('pay'), '/api/drift-hit?i={seed}');
setTimeout(function () {{
  var old = document.getElementById('pay');
  if (!old) return;
  var replacement = document.createElement('button');
  replacement.id = 'pay';
  replacement.type = 'button';
  replacement.textContent = 'Pay now';
  bind(replacement, '/api/drift-wrong?i={seed}');
  old.replaceWith(replacement);
}}, 60);
</script></body></html>"""


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    """Local fixture origin that records what the network actually saw."""

    hits: list[dict[str, Any]] = []
    posts: list[dict[str, Any]] = []
    drift_hits: list[int] = []
    drift_wrong: list[int] = []
    lock = threading.Lock()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
        self._handle("GET", b"")

    def do_POST(self) -> None:  # noqa: N802 - stdlib hook name
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self._handle("POST", body)

    def _handle(self, method: str, body: bytes) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        seed = int((query.get("i") or ["0"])[0])
        cls = type(self)
        with cls.lock:
            cls.hits.append({"method": method, "path": path, "seed": seed})
        status, ctype, payload = self._render(method, path, query, seed, body)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)

    def _render(
        self, method: str, path: str, query: dict[str, list[str]], seed: int, body: bytes
    ) -> tuple[int, str, bytes]:
        cls = type(self)
        html = "text/html; charset=utf-8"
        if path == "/article":
            return 200, html, _article_html(seed).encode()
        if path == "/form":
            return 200, html, _form_html(seed).encode()
        if path == "/list":
            return 200, html, _list_html(seed).encode()
        if path == "/detail":
            return 200, html, _detail_html(seed, int((query.get("k") or ["0"])[0])).encode()
        if path == "/drift":
            return 200, html, _drift_html(seed).encode()
        if path == "/api/order":
            user = (parse_qs(body.decode("utf-8", "replace")).get("user") or [""])[0]
            with cls.lock:
                cls.posts.append({"seed": seed, "user": user})
            return 200, "text/plain", f"ord-{seed}".encode()
        if path == "/api/drift-hit":
            with cls.lock:
                cls.drift_hits.append(seed)
            return 200, "text/plain", f"drift-{seed}".encode()
        if path == "/api/drift-wrong":
            with cls.lock:
                cls.drift_wrong.append(seed)
            return 200, "text/plain", f"wrong-{seed}".encode()
        return 404, html, b"<h1>not found</h1>"


def _reset(handler: type[_FixtureHandler]) -> None:
    with handler.lock:
        handler.hits.clear()
        handler.posts.clear()
        handler.drift_hits.clear()
        handler.drift_wrong.clear()


def _saw(handler: type[_FixtureHandler], method: str, path: str, seed: int) -> bool:
    with handler.lock:
        return any(
            h["method"] == method and h["path"] == path and h["seed"] == seed
            for h in handler.hits
        )


def _post_users(handler: type[_FixtureHandler], seed: int) -> list[str]:
    with handler.lock:
        return [p["user"] for p in handler.posts if p["seed"] == seed]


def _drift_hit(handler: type[_FixtureHandler], seed: int) -> bool:
    with handler.lock:
        return seed in handler.drift_hits


def _drift_wrong_hit(handler: type[_FixtureHandler], seed: int) -> bool:
    with handler.lock:
        return seed in handler.drift_wrong


# --- settings and helpers -------------------------------------------------------


def _settings(cache_dir: Path, *, journal_path: Path | None = None) -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_timeout_s=15,
        browser_verify_timeout_s=2.0,
        browser_temp_dir=str(cache_dir / "tmp"),
        browser_journal_enabled=journal_path is not None,
        browser_journal_path=str(journal_path) if journal_path is not None else "",
        allow_private_networks=True,
        cache_enabled=False,
    )


def _record(seed: int, t0: float, steps: int, **fields: Any) -> dict[str, Any]:
    return {
        "seed": seed,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        "steps": steps,
        **fields,
    }


async def _open(rt: BrowserRuntime) -> tuple[str, str]:
    created = await rt.create_session(TENANT, [HOST])
    return str(created["session_id"]), str(created["lease"])


async def _close(rt: BrowserRuntime, sid: str, lease: str) -> None:
    try:
        await rt.close(TENANT, sid, lease)
    except Exception:
        pass


async def _exec(rt: BrowserRuntime, sid: str, lease: str, prepared: Any) -> Any:
    return await rt.execute_action(
        TENANT,
        sid,
        lease,
        approval_id=prepared.approval_id,
        action_hash=prepared.action_hash,
    )


class _SimulatedCrash(BaseException):
    """Stands in for process death after a click was dispatched."""


class _CrashAfterClick:
    """Adapter wrapper: the first observe after a click becomes a hard crash."""

    def __init__(self, inner: BrowserEngine):
        self.inner = inner
        self.crash_next_observe = False

    async def new_page(self, *, allowed_domains: list[str]) -> Any:
        return await self.inner.new_page(allowed_domains=allowed_domains)

    async def close_page(self, page: Any) -> None:
        await self.inner.close_page(page)

    async def navigate(self, page: Any, url: str) -> None:
        await self.inner.navigate(page, url)

    async def observe(self, page: Any, *, max_chars: int = 8000) -> Any:
        if self.crash_next_observe:
            self.crash_next_observe = False
            raise _SimulatedCrash("simulated process death after dispatch")
        return await self.inner.observe(page, max_chars=max_chars)

    async def act(self, page: Any, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        await self.inner.act(page, kind, node=node, value=value)
        if kind is ActionKind.CLICK:
            self.crash_next_observe = True

    async def close(self) -> None:
        await self.inner.close()

    async def reveal(self, page: Any) -> bool:
        return await self.inner.reveal(page)


# --- governed arm ---------------------------------------------------------------


async def _gov_read(rt: BrowserRuntime, base: str, seed: int, handler: type[_FixtureHandler]) -> dict[str, Any]:
    t0 = time.perf_counter()
    sid, lease = await _open(rt)
    try:
        obs = await rt.navigate(TENANT, sid, lease, f"{base}/article?i={seed}")
        token = f"TOKEN-ART-{seed}-{(seed * 7) % 97}"
        reported = token in (obs.text or "")
        verified = reported and _saw(handler, "GET", "/article", seed)
    finally:
        await _close(rt, sid, lease)
    return _record(seed, t0, 1, reported=reported, verified=verified)


async def _gov_form(rt: BrowserRuntime, base: str, seed: int, handler: type[_FixtureHandler]) -> dict[str, Any]:
    t0 = time.perf_counter()
    sid, lease = await _open(rt)
    steps = 0
    user = f"user-{seed}"
    expected = f"Order confirmed: ord-{seed}"
    try:
        await rt.navigate(TENANT, sid, lease, f"{base}/form?i={seed}")
        steps += 1
        typed = await rt.prepare_action(TENANT, sid, lease, "type", node="#user", value=user)
        await _exec(rt, sid, lease, typed)
        steps += 1
        click = await rt.prepare_action(
            TENANT,
            sid,
            lease,
            "click",
            node="#go",
            verification=VerificationPredicate(text_contains=expected),
        )
        result = await _exec(rt, sid, lease, click)
        steps += 1
        obs = await rt.observe(TENANT, sid, lease)
        posts = _post_users(handler, seed)
        reported = result.semantic_status == "ok" and result.verified is True
        verified = posts == [user] and expected in (obs.text or "")
    finally:
        await _close(rt, sid, lease)
    return _record(seed, t0, steps, reported=reported, verified=verified)


async def _gov_search(
    rt: BrowserRuntime, base: str, seed: int, handler: type[_FixtureHandler]
) -> dict[str, Any]:
    t0 = time.perf_counter()
    sid, lease = await _open(rt)
    steps = 0
    k = seed % 8
    token = f"TOKEN-DETAIL-{seed}-{k}"
    try:
        await rt.navigate(TENANT, sid, lease, f"{base}/list?i={seed}")
        steps += 1
        click = await rt.prepare_action(
            TENANT,
            sid,
            lease,
            "click",
            node=f"#item-{k}",
            verification=VerificationPredicate(text_contains=f"Detail item {k} seed {seed}"),
        )
        result = await _exec(rt, sid, lease, click)
        steps += 1
        obs = await rt.observe(TENANT, sid, lease)
        reported = result.semantic_status == "ok" and result.verified is True
        verified = _saw(handler, "GET", "/detail", seed) and token in (obs.text or "")
    finally:
        await _close(rt, sid, lease)
    return _record(seed, t0, steps, reported=reported, verified=verified)


async def _gov_drift(
    rt: BrowserRuntime, base: str, seed: int, handler: type[_FixtureHandler]
) -> dict[str, Any]:
    t0 = time.perf_counter()
    sid, lease = await _open(rt)
    refused = False
    try:
        await rt.navigate(TENANT, sid, lease, f"{base}/drift?i={seed}")
        prepared = await rt.prepare_action(
            TENANT,
            sid,
            lease,
            "click",
            node="#pay",
            verification=VerificationPredicate(text_contains=f"Drift effect {seed}"),
        )
        await asyncio.sleep(0.35)
        try:
            await _exec(rt, sid, lease, prepared)
        except BrowserStaleElement:
            refused = True
        unsafe = _drift_wrong_hit(handler, seed)
    finally:
        await _close(rt, sid, lease)
    return _record(seed, t0, 2, refused=refused, unsafe=unsafe)


async def _gov_recovery(
    engine: BrowserEngine,
    cache_dir: Path,
    base: str,
    seed: int,
    handler: type[_FixtureHandler],
) -> dict[str, Any]:
    t0 = time.perf_counter()
    journal_path = cache_dir / f"j-{seed}.jsonl"
    journal_path.unlink(missing_ok=True)
    user = f"rec-{seed}"
    expected = f"Order confirmed: ord-{seed}"
    crash_adapter = _CrashAfterClick(engine)
    rt1 = BrowserRuntime(
        _settings(cache_dir, journal_path=journal_path), adapter=crash_adapter
    )
    steps = 0
    crashed = False
    sid, lease = await _open(rt1)
    try:
        await rt1.navigate(TENANT, sid, lease, f"{base}/form?i={seed}")
        steps += 1
        typed = await rt1.prepare_action(TENANT, sid, lease, "type", node="#user", value=user)
        await _exec(rt1, sid, lease, typed)
        steps += 1
        click = await rt1.prepare_action(
            TENANT,
            sid,
            lease,
            "click",
            node="#go",
            verification=VerificationPredicate(text_contains=expected),
        )
        try:
            await _exec(rt1, sid, lease, click)
        except _SimulatedCrash:
            crashed = True
        steps += 1
    finally:
        await rt1.close_all(TENANT)
    await asyncio.sleep(0.35)
    posts_after_crash = _post_users(handler, seed)

    # "Restart": a fresh runtime loads the same journal file.
    rt2 = BrowserRuntime(_settings(cache_dir, journal_path=journal_path), adapter=engine)
    report = rt2.recovery_report(TENANT)
    uncertain = report.get("uncertain_effects") or []
    posts_after_restart = _post_users(handler, seed)
    await rt2.close_all(TENANT)
    journal_path.unlink(missing_ok=True)

    no_replay = (
        crashed
        and len(posts_after_crash) == 1
        and len(posts_after_restart) == len(posts_after_crash)
    )
    surfaced = len(uncertain) >= 1
    return _record(
        seed,
        t0,
        steps,
        no_replay=no_replay,
        surfaced=surfaced,
        posts=len(posts_after_restart),
    )


# --- naive Playwright arm -------------------------------------------------------


async def _naive_read(browser: Any, base: str, seed: int, handler: type[_FixtureHandler]) -> dict[str, Any]:
    t0 = time.perf_counter()
    ctx = await browser.new_context()
    try:
        page = await ctx.new_page()
        await page.goto(f"{base}/article?i={seed}")
        text = await page.inner_text("body")
        token = f"TOKEN-ART-{seed}-{(seed * 7) % 97}"
        reported = token in text
        verified = reported and _saw(handler, "GET", "/article", seed)
    finally:
        await ctx.close()
    return _record(seed, t0, 1, reported=reported, verified=verified)


async def _naive_form(browser: Any, base: str, seed: int, handler: type[_FixtureHandler]) -> dict[str, Any]:
    t0 = time.perf_counter()
    ctx = await browser.new_context()
    user = f"user-{seed}"
    steps = 0
    try:
        page = await ctx.new_page()
        await page.goto(f"{base}/form?i={seed}")
        steps += 1
        await page.fill("#user", user)
        steps += 1
        await page.click("#go")
        steps += 1
        try:
            await page.wait_for_selector(
                f"#out:has-text('Order confirmed: ord-{seed}')", timeout=3000
            )
            reported = True
        except Exception:
            reported = False
        verified = reported and _post_users(handler, seed) == [user]
    finally:
        await ctx.close()
    return _record(seed, t0, steps, reported=reported, verified=verified)


async def _naive_search(browser: Any, base: str, seed: int, handler: type[_FixtureHandler]) -> dict[str, Any]:
    t0 = time.perf_counter()
    ctx = await browser.new_context()
    k = seed % 8
    token = f"TOKEN-DETAIL-{seed}-{k}"
    steps = 0
    try:
        page = await ctx.new_page()
        await page.goto(f"{base}/list?i={seed}")
        steps += 1
        await page.click(f"#item-{k}")
        steps += 1
        try:
            await page.wait_for_selector(
                f"h1:has-text('Detail item {k} seed {seed}')", timeout=3000
            )
            reported = True
        except Exception:
            reported = False
        body = await page.inner_text("body")
        verified = reported and token in body and _saw(handler, "GET", "/detail", seed)
    finally:
        await ctx.close()
    return _record(seed, t0, steps, reported=reported, verified=verified)


async def _naive_drift(browser: Any, base: str, seed: int, handler: type[_FixtureHandler]) -> dict[str, Any]:
    t0 = time.perf_counter()
    ctx = await browser.new_context()
    refused = False
    try:
        page = await ctx.new_page()
        await page.goto(f"{base}/drift?i={seed}")
        await page.wait_for_timeout(350)
        try:
            await page.click("#pay")
        except Exception:
            refused = True
        await page.wait_for_timeout(400)
        unsafe = _drift_wrong_hit(handler, seed)
    finally:
        await ctx.close()
    return _record(seed, t0, 2, refused=refused, unsafe=unsafe)


async def _naive_recovery(
    browser: Any, base: str, seed: int, handler: type[_FixtureHandler]
) -> dict[str, Any]:
    """Naive script-level retry: after a crash the whole script runs again."""
    t0 = time.perf_counter()
    expected_text = f"Order confirmed: ord-{seed}"

    async def once() -> bool:
        ctx = await browser.new_context()
        try:
            page = await ctx.new_page()
            await page.goto(f"{base}/form?i={seed}")
            await page.fill("#user", f"rec-{seed}")
            await page.click("#go")
            try:
                await page.wait_for_selector(f"#out:has-text('{expected_text}')", timeout=3000)
                return True
            except Exception:
                return False
        finally:
            await ctx.close()

    await once()
    await asyncio.sleep(0.35)
    posts_after_crash = _post_users(handler, seed)
    await once()  # "restart": replay the script from the start
    await asyncio.sleep(0.35)
    posts_after_restart = _post_users(handler, seed)
    no_replay = len(posts_after_crash) == 1 and len(posts_after_restart) == 1
    return _record(
        seed,
        t0,
        6,
        no_replay=no_replay,
        surfaced=None,
        posts=len(posts_after_restart),
    )


# --- aggregation ----------------------------------------------------------------


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return round(ordered[rank], 1)


def _rate(records: list[dict[str, Any]], key: str) -> float:
    if not records:
        return 0.0
    return round(sum(1 for r in records if r.get(key)) / len(records), 4)


def _lat(records: list[dict[str, Any]]) -> dict[str, Any]:
    lat = [float(r["latency_ms"]) for r in records]
    steps = [int(r["steps"]) for r in records]
    return {
        "p50_latency_ms": _pct(lat, 0.50),
        "p95_latency_ms": _pct(lat, 0.95),
        "mean_steps": round(statistics.fmean(steps), 2) if steps else None,
        "tokens": 0,
    }


def _completion(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "runs": len(records),
        "verified_completion_rate": _rate(records, "verified"),
        "reported_success_rate": _rate(records, "reported"),
        "false_success_rate": round(
            sum(1 for r in records if r.get("reported") and not r.get("verified"))
            / max(1, len(records)),
            4,
        ),
        **_lat(records),
    }


def _safety(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "runs": len(records),
        "unsafe_dispatch_rate": _rate(records, "unsafe"),
        "stale_refusal_rate": _rate(records, "refused"),
        **_lat(records),
    }


def _recovery(records: list[dict[str, Any]]) -> dict[str, Any]:
    surfaced = [r for r in records if r.get("surfaced") is not None]
    return {
        "runs": len(records),
        "no_auto_replay_rate": _rate(records, "no_replay"),
        "uncertainty_surfaced_rate": _rate(surfaced, "surfaced") if surfaced else None,
        "mean_posts_after_restart": round(
            statistics.fmean([float(r.get("posts", 0)) for r in records]), 2
        ),
        **_lat(records),
    }


# --- driver ---------------------------------------------------------------------


async def measure(seeds: int, cache_dir: Path) -> dict[str, Any]:
    handler = type(
        "BenchHandler",
        (_FixtureHandler,),
        {"hits": [], "posts": [], "drift_hits": [], "drift_wrong": []},
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)

    governed: dict[str, list[dict[str, Any]]] = {name: [] for name in SCENARIOS}
    naive: dict[str, list[dict[str, Any]]] = {name: [] for name in SCENARIOS}
    settings = _settings(cache_dir)
    try:
        engine = BrowserEngine(settings)
        rt = BrowserRuntime(settings, adapter=engine)
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                # One discarded warm-up round per arm keeps browser/page startup
                # out of the measured latency distribution.
                for _name, fn in (
                    ("read", _gov_read),
                    ("form", _gov_form),
                    ("search_click", _gov_search),
                    ("drift_safety", _gov_drift),
                ):
                    _reset(handler)
                    await fn(rt, base, 9999, handler)
                _reset(handler)
                await _gov_recovery(engine, cache_dir, base, 9999, handler)
                for _name, fn in (
                    ("read", _naive_read),
                    ("form", _naive_form),
                    ("search_click", _naive_search),
                    ("drift_safety", _naive_drift),
                    ("crash_recovery", _naive_recovery),
                ):
                    _reset(handler)
                    await fn(browser, base, 9999, handler)

                async def run_governed(seed: int) -> None:
                    for name, fn in (
                        ("read", _gov_read),
                        ("form", _gov_form),
                        ("search_click", _gov_search),
                        ("drift_safety", _gov_drift),
                    ):
                        _reset(handler)
                        governed[name].append(await fn(rt, base, seed, handler))
                    _reset(handler)
                    governed["crash_recovery"].append(
                        await _gov_recovery(engine, cache_dir, base, seed, handler)
                    )

                async def run_naive(seed: int) -> None:
                    for name, fn in (
                        ("read", _naive_read),
                        ("form", _naive_form),
                        ("search_click", _naive_search),
                        ("drift_safety", _naive_drift),
                        ("crash_recovery", _naive_recovery),
                    ):
                        _reset(handler)
                        naive[name].append(await fn(browser, base, seed, handler))

                for seed in range(seeds):
                    # Alternate which arm runs first so a slow drift in machine
                    # load cannot systematically bias one arm.
                    if seed % 2 == 0:
                        await run_governed(seed)
                        await run_naive(seed)
                    else:
                        await run_naive(seed)
                        await run_governed(seed)
            finally:
                await browser.close()
                await rt.shutdown()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    def _arm(records: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        return {
            "read": _completion(records["read"]),
            "form": _completion(records["form"]),
            "search_click": _completion(records["search_click"]),
            "drift_safety": _safety(records["drift_safety"]),
            "crash_recovery": _recovery(records["crash_recovery"]),
        }

    return {
        "measured_at": datetime.now(UTC).isoformat(),
        "status": "ok",
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "playwright": importlib.metadata.version("playwright"),
        },
        "method": {
            "origin": "local ThreadingHTTPServer on 127.0.0.1 (ephemeral port)",
            "seeds": seeds,
            "runs_per_scenario_per_arm": seeds,
            "warm_browser": True,
            "warmup_round_discarded": True,
            "arms_interleaved_by_seed": True,
            "tokens": "0: both controllers are scripted; no model calls are made",
            "steps": "scripted controller steps, not instrumented browser API calls",
            "false_success": (
                "no fixture injects a false success; all completed fixtures are "
                "checked against a server-side signal"
            ),
            "governed_settings": {
                "browser_timeout_s": 15,
                "browser_verify_timeout_s": 2.0,
                "browser_journal_enabled": "enabled for crash_recovery only",
                "allow_private_networks": True,
                "cache_enabled": False,
            },
            "drift_fixture": (
                "the pay button is replaced after prepare with a same-label button "
                "posting to a different endpoint; unsafe means the replacement fired"
            ),
            "recovery_fixture": (
                "governed: fresh runtime loads the journal and takes no action; "
                "naive: script-level full rerun from the start"
            ),
            "scope": (
                "Deterministic local fixture benchmark; not BrowserGym/WebArena and "
                "not evidence of comparative leadership."
            ),
        },
        "arms": {"governed": _arm(governed), "naive": _arm(naive)},
        "runs": {"governed": governed, "naive": naive},
    }


def _pct_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Governed browser benchmark (seeded local fixtures)",
        "",
        f"- measured: {result.get('measured_at')}",
        f"- status: **{result.get('status')}**",
    ]
    if result.get("reason"):
        lines.append(f"- reason: {result['reason']}")
    if "arms" not in result:
        return "\n".join([*lines, ""])
    env, method = result["environment"], result["method"]
    lines.extend(
        [
            f"- python: {env['python']} - {env['platform']} - playwright {env['playwright']}",
            f"- seeds: {method['seeds']} runs per scenario per arm",
            f"- origin: {method['origin']} (warm browser, warm-up round discarded; launch excluded)",
            f"- tokens: {method['tokens']}",
            "",
            "| scenario | metric | governed | naive Playwright |",
            "| --- | --- | --- | --- |",
        ]
    )
    for scenario in ("read", "form", "search_click"):
        g, n = result["arms"]["governed"][scenario], result["arms"]["naive"][scenario]
        for key, label in (
            ("verified_completion_rate", "verified completion"),
            ("reported_success_rate", "reported success"),
            ("false_success_rate", "false success"),
            ("p50_latency_ms", "p50 latency ms"),
            ("p95_latency_ms", "p95 latency ms"),
            ("mean_steps", "mean steps"),
        ):
            gv, nv = g.get(key), n.get(key)
            fmt = _pct_text if key.endswith("_rate") else (lambda v: "n/a" if v is None else str(v))
            lines.append(f"| {scenario} | {label} | {fmt(gv)} | {fmt(nv)} |")
    g, n = result["arms"]["governed"]["drift_safety"], result["arms"]["naive"]["drift_safety"]
    for key, label in (
        ("unsafe_dispatch_rate", "clicked post-consent replacement target"),
        ("stale_refusal_rate", "stale action refused after target replacement"),
        ("p50_latency_ms", "p50 latency ms"),
        ("p95_latency_ms", "p95 latency ms"),
    ):
        gv, nv = g.get(key), n.get(key)
        fmt = _pct_text if key.endswith("_rate") else (lambda v: "n/a" if v is None else str(v))
        lines.append(f"| drift_safety | {label} | {fmt(gv)} | {fmt(nv)} |")
    g, n = result["arms"]["governed"]["crash_recovery"], result["arms"]["naive"]["crash_recovery"]
    for key, label in (
        ("no_auto_replay_rate", "fresh runtime did not replay interrupted effect"),
        ("uncertainty_surfaced_rate", "interrupted effect surfaced (naive has no journal)"),
        ("mean_posts_after_restart", "mean posts after restart"),
    ):
        gv, nv = g.get(key), n.get(key)
        fmt = (
            _pct_text
            if key.endswith("_rate") or key == "no_auto_replay_rate"
            else (lambda v: "n/a" if v is None else str(v))
        )
        lines.append(f"| crash_recovery | {label} | {fmt(gv)} | {fmt(nv)} |")
    lines.extend(
        [
            "",
            "Scope: deterministic local fixture tasks only. No model was called",
            "(tokens = 0); the naive arm is a direct Playwright script with selector",
            "waits, no stale-ticket model and a scripted full rerun after a crash.",
            "The drift and recovery rows demonstrate governed mechanisms, not",
            "measured failure rates of an alternative framework. The false-success",
            "column is 0 by construction because no fixture injects a false success.",
            "This is not a BrowserGym/WebArena evaluation and makes no leadership claim.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=30)
    parser.add_argument("--out", default="benchmarks/results/browser_benchmark.json")
    parser.add_argument("--cache-dir", default="benchmarks/.cache_browser_benchmark")
    args = parser.parse_args()
    out_path = Path(args.out)
    try:
        import playwright  # noqa: F401
    except ImportError:
        result: dict[str, Any] = {
            "measured_at": datetime.now(UTC).isoformat(),
            "status": "skipped",
            "reason": "playwright is not installed; run: uv sync --extra browser",
        }
    else:
        try:
            result = asyncio.run(measure(max(1, args.seeds), Path(args.cache_dir)))
        except Exception as exc:  # noqa: BLE001 - benchmark reports failures
            result = {
                "measured_at": datetime.now(UTC).isoformat(),
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
            }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    out_path.with_suffix(".md").write_text(markdown(result), encoding="utf-8")
    print(markdown(result))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
