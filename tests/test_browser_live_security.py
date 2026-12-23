"""Attacks run against a real headless Chromium, not a fake page.

Everything else in the browser test suite drives ``FakeBrowserEngine``: fast,
deterministic, and able to simulate a hostile document. That leaves one gap no
amount of faking closes - whether the *real* launch path, the loopback egress
proxy and the Playwright routing hooks actually enforce the same policy. A
policy that only exists in a stub proves nothing about the browser a tenant
gets.

These tests are opt-in. They need a Playwright browser and a writable temp
directory:

    WEBLENS_LIVE_BROWSER=1 \
    PLAYWRIGHT_BROWSERS_PATH=<cache> \
    pytest tests/test_browser_live_security.py

They are skipped (not silently passed) when the browser is unavailable, so a
CI box without Chromium reports "skipped" rather than a false green.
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
from weblens.errors import BlockedURLError, BrowserDomainBlocked

LIVE = os.environ.get("WEBLENS_LIVE_BROWSER") == "1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Handler(http.server.BaseHTTPRequestHandler):
    """A deliberately hostile origin: bounce, echo, and a "metadata" endpoint."""

    routes: dict[str, object] = {}
    hits: list[str] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib hook signature
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
        type(self).hits.append(self.path)
        handler = type(self).routes.get(self.path.split("?")[0])
        if handler is not None:
            status, headers, body = handler  # type: ignore[misc]
        else:
            status, headers, body = 200, {"Content-Type": "text/html"}, b"<h1>ok</h1>"
        self.send_response(status)
        for key, value in headers.items():  # type: ignore[union-attr]
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def origin() -> Iterator[tuple[str, type[_Handler]]]:
    port = _free_port()
    handler = type("H", (_Handler,), {"routes": {}, "hits": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _browser(tmp_path: Path, *, private: bool = False) -> BrowserEngine:
    return BrowserEngine(
        Settings(
            browser_timeout_s=10,
            browser_temp_dir=str(tmp_path / "tmp"),
            allow_private_networks=private,
        )
    )


def _run(coro):
    return asyncio.run(coro)


live = pytest.mark.skipif(not LIVE, reason="set WEBLENS_LIVE_BROWSER=1 to run real-browser tests")


@live
def test_real_browser_reads_a_page(origin, tmp_path: Path) -> None:
    base, _handler = origin

    async def go() -> str:
        engine = _browser(tmp_path, private=True)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/")
            observation = await engine.observe(page, max_chars=2000)
            return observation.text
        finally:
            await engine.close()

    assert "ok" in _run(go())


@live
def test_loopback_destination_is_refused_by_policy(origin, tmp_path: Path) -> None:
    """Without the private-network opt-in, loopback is refused before any request."""
    base, handler = origin

    async def go() -> None:
        engine = _browser(tmp_path, private=False)
        try:
            page = await engine.new_page(allowed_domains=[base])
            await engine.navigate(page, base + "/")
        finally:
            await engine.close()

    with pytest.raises(BlockedURLError):
        _run(go())
    # The policy must have stopped it before the local server saw traffic.
    assert handler.hits == []


@live
def test_redirect_to_metadata_is_not_followed(origin, tmp_path: Path) -> None:
    """A 302 toward cloud metadata must be stopped, not followed."""
    base, handler = origin
    handler.routes["/bounce"] = (
        302,
        {"Location": "http://169.254.169.254/latest/meta-data/"},
        b"",
    )

    async def go() -> None:
        engine = _browser(tmp_path, private=True)
        try:
            page = await engine.new_page(allowed_domains=[base])
            # Even with private networks allowed, metadata is the one address the
            # policy rejects unconditionally (BLOCKED_IPS is checked first).
            with pytest.raises(BrowserDomainBlocked):
                await engine.navigate(page, base + "/bounce")
        finally:
            await engine.close()

    _run(go())
    assert "/bounce" in handler.hits
