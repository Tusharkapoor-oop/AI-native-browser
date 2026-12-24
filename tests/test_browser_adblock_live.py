"""Real-Chromium proof for the ad/tracker content filter.

Run with::

    WEBLENS_LIVE_BROWSER=1 \
    PLAYWRIGHT_BROWSERS_PATH=<cache> \
    pytest tests/test_browser_adblock_live.py

The fixture page loads scripts and fetch calls from an ad path on a local
origin. The test asserts the *local HTTP server never sees* the blocked
requests and that cosmetic CSS and site-specific exception rules take effect
in the rendered DOM. Skipped (not silently green) without a browser.
"""

from __future__ import annotations

import asyncio
import http.server
import os
import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from weblens.browser.engine import BrowserEngine
from weblens.config import Settings

LIVE = os.environ.get("WEBLENS_LIVE_BROWSER") == "1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


PAGE = b"""<!doctype html>
<html><head><title>Adblock fixture</title></head>
<body>
<p id="content">Article body stays visible.</p>
<div id="ad-slot" class="ad-slot">Generic ad slot</div>
<div id="generic-ad" class="generic-ad">Generic filter-list ad</div>
<div id="rescued-ad" class="rescued">Rescued by site exception</div>
<div id="site-ad" class="site-sponsored">Site-specific ad</div>
<script src="/ads/tracker.js"></script>
<script src="/should-not-block.js"></script>
<script src="/app.js"></script>
<script>fetch('/ads/beacon').catch(() => {});</script>
</body></html>
"""


CSP_PAGE = b"""<!doctype html>
<html><head><title>CSP adblock fixture</title></head>
<body>
<p id="content">Article body stays visible.</p>
<div id="ad-slot" class="ad-slot">Generic ad slot</div>
<div id="generic-ad" class="generic-ad">Generic filter-list ad</div>
<div id="rescued" class="rescued">Rescued by site exception</div>
<div id="site-ad" class="site-sponsored">Site-specific ad</div>
</body></html>
"""

CSP_HEADER = "default-src 'self'; style-src 'self'; script-src 'self'"


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
    hits: list[str] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        path = self.path.split("?")[0]
        type(self).hits.append(path)
        route = type(self).routes.get(path)
        if route is None:
            status, headers, body = 404, {"Content-Type": "text/html"}, b"<h1>not found</h1>"
        else:
            status, headers, body = route
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def origin() -> Iterator[tuple[str, type[_Handler]]]:
    port = _free_port()
    handler = type(
        "H",
        (_Handler,),
        {
            "routes": {
                "/": (200, {"Content-Type": "text/html"}, PAGE),
                "/ads/tracker.js": (
                    200,
                    {"Content-Type": "application/javascript"},
                    b"window.__trackerLoaded = true;",
                ),
                "/should-not-block.js": (
                    200,
                    {"Content-Type": "application/javascript"},
                    b"window.__allowedScript = true;",
                ),
                "/app.js": (
                    200,
                    {"Content-Type": "application/javascript"},
                    b"window.__appLoaded = true;",
                ),
                "/ads/beacon": (200, {"Content-Type": "text/plain"}, b"ok"),
            },
            "hits": [],
        },
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run(coro):
    return asyncio.run(coro)


live = pytest.mark.skipif(not LIVE, reason="set WEBLENS_LIVE_BROWSER=1 to run real-browser tests")


@live
def test_real_chromium_blocks_filter_requests_and_hides_cosmetic_ads(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin
    filter_list = tmp_path / "adblock-live-filters.txt"
    filter_list.write_text(
        "\n".join(
            [
                "! live test list",
                "||127.0.0.1/ads/$domain=127.0.0.1,script",
                "/ads/beacon$domain=127.0.0.1,xmlhttprequest",
                "/should-not-block.js$domain=not-this-origin.example",
                "##.generic-ad",
                "##.rescued",
                "127.0.0.1##.site-sponsored",
                "127.0.0.1#@#.rescued",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    settings = Settings(
        browser_timeout_s=15,
        browser_temp_dir=str(tmp_path / "tmp"),
        allow_private_networks=True,
        browser_adblock_filter_lists=str(filter_list),
    )

    async def go() -> dict[str, object]:
        engine = BrowserEngine(settings)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/")
            await page.wait_for_timeout(400)
            return await page.evaluate(
                """() => {
                  const display = (id) => getComputedStyle(document.getElementById(id)).display;
                  return {
                    trackerLoaded: Boolean(window.__trackerLoaded),
                    allowedScript: Boolean(window.__allowedScript),
                    appLoaded: Boolean(window.__appLoaded),
                    contentDisplay: display('content'),
                    adSlotDisplay: display('ad-slot'),
                    genericAdDisplay: display('generic-ad'),
                    rescuedAdDisplay: display('rescued-ad'),
                    siteAdDisplay: display('site-ad'),
                  };
                }"""
            )
        finally:
            await engine.close()

    observed = _run(go())

    assert observed["trackerLoaded"] is False
    assert observed["allowedScript"] is True
    assert observed["appLoaded"] is True
    assert observed["contentDisplay"] != "none"
    assert observed["adSlotDisplay"] == "none"
    assert observed["genericAdDisplay"] == "none"
    # The site exception rescues .generic-ad on this origin.
    assert observed["rescuedAdDisplay"] != "none"
    assert observed["siteAdDisplay"] == "none"

    # The network really never received the blocked requests.
    assert "/" in handler.hits
    assert "/app.js" in handler.hits
    assert "/should-not-block.js" in handler.hits
    assert "/ads/tracker.js" not in handler.hits
    assert "/ads/beacon" not in handler.hits


@live
def test_real_chromium_hides_ads_under_strict_csp_including_dynamic_nodes(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin
    handler.routes["/csp"] = (
        200,
        {"Content-Type": "text/html", "Content-Security-Policy": CSP_HEADER},
        CSP_PAGE,
    )
    filter_list = tmp_path / "adblock-live-csp-filters.txt"
    filter_list.write_text(
        "\n".join(
            [
                "! strict-CSP live test list",
                "##.generic-ad",
                "##.rescued",
                "127.0.0.1##.site-sponsored",
                "127.0.0.1#@#.rescued",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    settings = Settings(
        browser_timeout_s=15,
        browser_temp_dir=str(tmp_path / "tmp"),
        allow_private_networks=True,
        browser_adblock_filter_lists=str(filter_list),
    )

    async def go() -> tuple[dict[str, object], dict[str, object]]:
        engine = BrowserEngine(settings)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/csp")
            await page.wait_for_timeout(400)
            before = await page.evaluate(
                """() => {
                  const display = (id) => getComputedStyle(document.getElementById(id)).display;
                  const state = window.__weblensCosmetic || { modes: {} };
                  return {
                    contentDisplay: display('content'),
                    adSlotDisplay: display('ad-slot'),
                    genericAdDisplay: display('generic-ad'),
                    rescuedDisplay: display('rescued'),
                    siteAdDisplay: display('site-ad'),
                    mode: state.modes['weblens-adblock-style'] || '',
                    siteMode: state.modes['weblens-adblock-site-style'] || '',
                  };
                }"""
            )
            # Simulate an ad slot inserted after load; the CSP fallback must
            # still cover it (adopted stylesheet or MutationObserver).
            await page.evaluate(
                """() => {
                  const node = document.createElement('div');
                  node.id = 'dynamic-ad';
                  node.className = 'generic-ad';
                  node.textContent = 'Late ad slot';
                  document.body.appendChild(node);
                }"""
            )
            await page.wait_for_timeout(300)
            after = await page.evaluate(
                """() => ({
                  dynamicAdDisplay: getComputedStyle(document.getElementById('dynamic-ad')).display,
                  rescuedDisplay: getComputedStyle(document.getElementById('rescued')).display,
                  contentDisplay: getComputedStyle(document.getElementById('content')).display,
                })"""
            )
            return before, after
        finally:
            await engine.close()

    before, after = _run(go())

    assert before["contentDisplay"] != "none"
    assert before["adSlotDisplay"] == "none"
    assert before["genericAdDisplay"] == "none"
    assert before["rescuedDisplay"] != "none"
    assert before["siteAdDisplay"] == "none"
    # Strict CSP blocked the <style> tag, so the constructed stylesheet path
    # (or the inline observer fallback) must have taken over.
    assert before["mode"] in {"adopted", "inline"}
    assert before["siteMode"] in {"adopted", "inline"}
    assert after["dynamicAdDisplay"] == "none"
    assert after["rescuedDisplay"] != "none"
    assert after["contentDisplay"] != "none"


@live
def test_real_chromium_reports_challenge_page_without_bypassing(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin
    handler.routes["/challenge"] = (
        200,
        {"Content-Type": "text/html"},
        b"<html><head><title>Just a moment...</title></head>"
        b"<body>Please verify you are human. Complete the CAPTCHA to continue.</body></html>",
    )
    settings = Settings(
        browser_timeout_s=15,
        browser_temp_dir=str(tmp_path / "tmp"),
        allow_private_networks=True,
    )

    async def go() -> tuple[bool, str]:
        engine = BrowserEngine(settings)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/challenge")
            observation = await engine.observe(page, max_chars=2000)
            return observation.challenge, observation.challenge_vendor
        finally:
            await engine.close()

    challenge, vendor = _run(go())
    assert challenge is True
    # A "Just a moment..." interstitial classifies as a Cloudflare-style wall.
    assert vendor == "cloudflare"
    assert "/challenge" in handler.hits


def _cosmetic_toggle_run(base: str, tmp_path: Path, toggle: str) -> dict[str, object]:
    filter_list = tmp_path / f"adblock-live-{toggle}-filters.txt"
    filter_list.write_text(
        "\n".join(
            [
                f"! cosmetic {toggle} live test list",
                "##.generic-ad",
                "127.0.0.1##.site-sponsored",
                f"@@||127.0.0.1^${toggle}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    settings = Settings(
        browser_timeout_s=15,
        browser_temp_dir=str(tmp_path / f"tmp-{toggle}"),
        allow_private_networks=True,
        browser_adblock_filter_lists=str(filter_list),
    )

    async def go() -> dict[str, object]:
        engine = BrowserEngine(settings)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/")
            await page.wait_for_timeout(400)
            return await page.evaluate(
                """() => {
                  const display = (id) => getComputedStyle(document.getElementById(id)).display;
                  return {
                    contentDisplay: display('content'),
                    genericAdDisplay: display('generic-ad'),
                    siteAdDisplay: display('site-ad'),
                  };
                }"""
            )
        finally:
            await engine.close()

    return _run(go())


@live
def test_real_chromium_generichide_keeps_site_cosmetic_only(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, _handler = origin
    observed = _cosmetic_toggle_run(base, tmp_path, "generichide")
    assert observed["contentDisplay"] != "none"
    # The generic stylesheet is skipped on this host...
    assert observed["genericAdDisplay"] != "none"
    # ...while the site-specific sheet is still applied.
    assert observed["siteAdDisplay"] == "none"


@live
def test_real_chromium_specifichide_keeps_generic_cosmetic_only(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, _handler = origin
    observed = _cosmetic_toggle_run(base, tmp_path, "specifichide")
    assert observed["contentDisplay"] != "none"
    # Generic selectors still hide generic ads...
    assert observed["genericAdDisplay"] == "none"
    # ...but domain-specific selectors are suppressed.
    assert observed["siteAdDisplay"] != "none"


@live
def test_real_chromium_closes_unexpected_popup_and_aborts_its_request(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin
    handler.routes["/popup"] = (
        200,
        {"Content-Type": "text/html"},
        b"<html><head><title>Popup</title></head><body>unexpected popup</body></html>",
    )
    settings = Settings(
        browser_timeout_s=15,
        browser_temp_dir=str(tmp_path / "tmp-popup"),
        allow_private_networks=True,
        browser_adblock_bundled_lists=False,
    )

    async def go() -> tuple[int, bool]:
        engine = BrowserEngine(settings)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/")
            context = page.context
            await page.evaluate("() => { window.open('/popup', '_blank'); }")
            await page.wait_for_timeout(900)
            return len(context.pages), bool(await page.evaluate("() => document.title === 'Adblock fixture'"))
        finally:
            await engine.close()

    open_pages, main_page_alive = _run(go())
    assert open_pages == 1
    assert main_page_alive is True
    # Context-level routing aborted the popup document before it hit the server.
    assert "/popup" not in handler.hits
