"""Real-Chromium end-to-end test for the ``/browser`` live activity dashboard.

Starts the real dashboard routes behind the MCP API-key middleware and drives
the real :class:`BrowserRuntime` (with the deterministic ``FakeBrowserEngine``
seam) to produce activity. Headless Chromium then uses the dashboard the way an
operator does: sign-in error and redirect, cookie flags, the live activity
feed, category filters, search, excerpt expansion, polling of new events,
live pause/resume, session observation (lease prompt), the approvals panel,
the adblock badge, narrow-layout collapse and sign-out.

Run with::

    WEBLENS_LIVE_BROWSER=1 pytest tests/test_browser_dashboard_live.py

Skipped (not silently passed) when not opted in or Playwright/Chromium is
unavailable. Waits poll from Python instead of ``page.wait_for_function`` so
the test never fights the dashboard's strict CSP (no ``unsafe-eval``).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from weblens.browser.dashboard import create_dashboard
from weblens.browser.engine import ActionKind, FakeBrowserEngine
from weblens.browser.runtime import BrowserRuntime
from weblens.cli import _ApiKeyAuth, _SecurityHeaders
from weblens.config import Settings
from weblens.tenancy import ApiKeyRegistry

LIVE = os.environ.get("WEBLENS_LIVE_BROWSER") == "1"
live = pytest.mark.skipif(not LIVE, reason="set WEBLENS_LIVE_BROWSER=1 to run real-browser tests")

KEY = "ui-e2e-key-51f0a2d9"
TENANT = "ui-tenant"


def _wait_until(predicate: Any, timeout: float = 10.0, interval: float = 0.2) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@live
def test_real_chromium_dashboard_ui_flow(tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    import uvicorn
    from starlette.applications import Starlette

    settings = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=True,
        allow_private_networks=True,
        browser_timeout_s=15,
        browser_temp_dir=str(tmp_path / "browser"),
        cache_dir=tmp_path / "cache",
        api_keys=json.dumps({TENANT: KEY}),
        browser_max_text_chars=1200,
        browser_max_steps=20,
    )
    registry = ApiKeyRegistry({TENANT: KEY})
    adapter = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=adapter)
    dashboard = create_dashboard(settings, registry, runtime=runtime)
    app = Starlette(routes=list(dashboard.routes))
    app.add_middleware(_ApiKeyAuth, registry=registry, failure_limit=60, trust_proxy_headers=False)
    app.add_middleware(_SecurityHeaders)

    port = _free_port()
    loop = asyncio.new_event_loop()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        proxy_headers=False,
    )
    server = uvicorn.Server(config)

    def serve() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.serve())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert _wait_until(lambda: server.started, 15, 0.05), "dashboard server did not start"

    def run_coro(coro: Any, timeout: float = 60.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)

    base = f"http://127.0.0.1:{port}"
    try:
        session_id, lease = "", ""

        async def seed() -> list[str]:
            nonlocal session_id, lease
            created = await runtime.create_session(TENANT, allowed_domains=["example.com"], label="apply to role")
            session_id, lease = created["session_id"], created["lease"]
            page = adapter.pages[0]
            page.title = "Careers"
            page.text = "Senior engineer role at Example. " + ("Apply now. " * 50)
            await runtime.navigate(TENANT, session_id, lease, "https://example.com/jobs?token=SECRET123&role=eng")
            await runtime.observe(TENANT, session_id, lease)
            down = await runtime.prepare_action(TENANT, session_id, lease, ActionKind.SCROLL, value="800")
            await runtime.execute_action(TENANT, session_id, lease, action_hash=down.action_hash)
            up = await runtime.prepare_action(TENANT, session_id, lease, ActionKind.SCROLL, value="-300")
            await runtime.execute_action(TENANT, session_id, lease, action_hash=up.action_hash)
            typed = await runtime.prepare_action(
                TENANT, session_id, lease, ActionKind.TYPE, node="input#name", value="Ada"
            )
            await runtime.execute_action(TENANT, session_id, lease, action_hash=typed.action_hash)
            await runtime.prepare_action(TENANT, session_id, lease, ActionKind.CLICK, node="button#apply")
            await runtime.prepare_action(
                TENANT,
                session_id,
                lease,
                ActionKind.TYPE,
                node="input#password",
                value="hunter2-secret",
                sensitive=True,
            )
            page.title = "Just a moment..."
            page.text = "Please verify you are human"
            await runtime.navigate(TENANT, session_id, lease, "https://example.com/challenge")
            page.title = "Live page"
            page.text = "Live observation text for the selected session."
            return [entry["event"] for entry in runtime.activity(TENANT)]

        seeded_events = run_coro(seed())
        assert len(seeded_events) >= 11, seeded_events

        with sync_api.sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport={"width": 1400, "height": 900})
                page = context.new_page()
                page_errors: list[str] = []
                console_errors: list[str] = []
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                )

                page.goto(base + "/browser?probe=1", wait_until="domcontentloaded", timeout=20000)
                assert page.title() == "WebLens sign in"
                assert KEY not in page.url

                # Wrong key: inline error, input cleared, stays on the sign-in page.
                page.fill("#k", "definitely-wrong")
                page.click("#b")
                assert _wait_until(lambda: bool((page.text_content("#err") or "").strip()), 8), "error did not appear"
                err_text = (page.text_content("#err") or "").strip()
                assert "invalid" in err_text.lower() and page.title() == "WebLens sign in", err_text
                assert page.input_value("#k") == ""

                # Valid key: HttpOnly SameSite=Strict cookie, redirect without key in URL.
                page.fill("#k", KEY)
                page.click("#b")
                assert _wait_until(lambda: page.title() == "WebLens browser", 15), page.title()
                assert _wait_until(lambda: page.locator("#feed").count() > 0, 10)
                dash_cookie = next((c for c in context.cookies() if c["name"] == "weblens_dashboard"), None)
                assert dash_cookie is not None
                assert dash_cookie.get("httpOnly") is True and dash_cookie.get("sameSite") == "Strict", dash_cookie
                assert KEY not in page.url

                # Seeded activity renders with URLs/excerpts redacted.
                assert _wait_until(lambda: page.locator("#feed .ev").count() >= 11, 10), page.inner_text("#feed")
                rows = page.locator("#feed .ev").count()
                feed_text = page.inner_text("#feed")
                assert "SECRET123" not in page.content() and "hunter2" not in page.content()
                assert "REDACTED" in feed_text
                # What the agent did is readable at a glance: scroll direction
                # and distance, read size and the intent tag for an application.
                assert "scroll down 800 px" in feed_text and "scroll up 300 px" in feed_text, feed_text
                assert "application" in feed_text, feed_text
                assert "paragraph" in feed_text and " chars" in feed_text, feed_text
                status_text = (page.text_content("#act-status") or "").strip()
                assert "/" in status_text and "events" in status_text, status_text

                def kind_labels() -> list[str]:
                    return page.eval_on_selector_all(
                        "#feed .ev .line > .kind:first-child", "els => els.map(e => e.textContent)"
                    )

                page.click('#act-tools button.chip[data-cat="read"]')
                labels = kind_labels()
                assert labels and all(lbl == "read" for lbl in labels), labels
                page.click('#act-tools button.chip[data-cat="scroll"]')
                labels = kind_labels()
                assert labels and all("scroll" in lbl for lbl in labels), labels
                assert len(labels) == 4, labels
                page.click('#act-tools button.chip[data-cat="approval"]')
                labels = kind_labels()
                assert labels and all("approval" in lbl for lbl in labels), labels
                page.click('#act-tools button.chip[data-cat="alert"]')
                labels = kind_labels()
                alerts = ("challenge", "blocked", "error")
                assert labels and all(any(a in lbl for a in alerts) for lbl in labels), labels
                page.click('#act-tools button.chip[data-cat="nav"]')
                labels = kind_labels()
                assert labels and all(lbl == "navigate" for lbl in labels), labels
                page.click('#act-tools button.chip[data-cat="all"]')
                assert page.locator("#feed .ev").count() == rows

                # Search: narrows, reports no match, clears.
                page.fill("#q", "jobs")
                assert _wait_until(
                    lambda: 0 < page.locator("#feed .ev").count() < rows
                    and "jobs" in page.inner_text("#feed").lower(),
                    3,
                )
                page.fill("#q", "zzz-no-such-activity")
                assert _wait_until(
                    lambda: "No events match this filter." in page.inner_text("#feed")
                    and (page.text_content("#act-status") or "").strip().startswith("0/"),
                    3,
                )
                page.fill("#q", "")
                assert _wait_until(lambda: page.locator("#feed .ev").count() == rows, 3)

                # Excerpts expand and collapse on click.
                excerpts = page.locator("#feed .ev .x.clickable")
                assert excerpts.count() > 0
                first = excerpts.first
                before = first.get_attribute("class") or ""
                first.click()
                opened = first.get_attribute("class") or ""
                first.click()
                closed = first.get_attribute("class") or ""
                assert "open" not in before.split() and "open" in opened.split() and "open" not in closed.split()

                # Live polling picks up a new real runtime navigation, redacted.
                async def live_nav() -> Any:
                    return await runtime.navigate(
                        TENANT, session_id, lease, "https://example.com/live?token=SECRET999&role=eng"
                    )

                run_coro(live_nav())
                assert _wait_until(lambda: "example.com/live" in page.inner_text("#feed"), 12), (
                    page.inner_text("#feed")[-600:]
                )
                assert "SECRET999" not in page.content() and "REDACTED" in page.inner_text("#feed")

                # Pausing live freezes the view; resuming catches up.
                page.click("#live")
                assert (page.text_content("#live") or "").strip() == "live: off"
                assert page.get_attribute("#live", "aria-pressed") == "false"
                runtime._record_activity(TENANT, "note", summary="while-live-off-marker")
                page.wait_for_timeout(3200)
                assert "while-live-off-marker" not in page.inner_text("#feed")
                page.click("#live")
                assert _wait_until(lambda: "while-live-off-marker" in page.inner_text("#feed"), 8)

                # Session list and watching (lease prompt) work.
                assert _wait_until(lambda: page.locator("#sessions .sess .u").count() > 0, 8)
                sessions_text = page.inner_text("#sessions")
                assert "example.com/live" in sessions_text and "apply to role" in sessions_text, sessions_text
                dialog_seen: list[str] = []

                def on_dialog(dialog: Any) -> None:
                    dialog_seen.append(dialog.message)
                    dialog.accept(lease)

                page.once("dialog", on_dialog)
                page.locator("#sessions .sess", has_text="example.com/live").first.click()
                assert _wait_until(lambda: "Live page" in (page.text_content("#meta") or ""), 10), (
                    page.text_content("#meta")
                )
                assert "Live observation text" in (page.text_content("#text") or "")
                assert dialog_seen, "watching a session must prompt for the lease"

                # Approvals panel lists the latest ticket and never the secret value.
                # Navigation leaves only the latest prepared ticket listed (executing
                # it later fails as stale), so the sensitive type approval is shown.
                assert _wait_until(lambda: page.locator("#approvals .appr").count() >= 1, 8)
                approvals_text = (page.inner_text("#approvals")).lower()
                approvals_html = page.inner_html("#approvals")
                assert "pending approvals (1)" in approvals_text, approvals_text
                assert "input#password" in approvals_text and "sensitive" in approvals_text, approvals_text
                assert "hunter2-secret" not in approvals_html

                assert "adblock" in (page.text_content("#adblock-badge") or "").lower()

                # Narrow viewports collapse the three-column grid to one column.
                narrow = context.new_page()
                try:
                    narrow.set_viewport_size({"width": 700, "height": 1000})
                    narrow.goto(base + "/browser", wait_until="domcontentloaded", timeout=20000)
                    assert _wait_until(lambda: narrow.locator("#feed").count() > 0, 8)
                    columns = narrow.evaluate("getComputedStyle(document.querySelector('main')).gridTemplateColumns")
                    assert len(columns.split()) == 1, columns
                finally:
                    narrow.close()

                # Sign out returns to the form and revokes the cookie.
                page.click("#signout")
                assert _wait_until(lambda: page.title() == "WebLens sign in", 10), page.title()
                assert not [c for c in context.cookies() if c["name"] == "weblens_dashboard"]

                assert not page_errors, page_errors[:3]
                unexpected_console = [e for e in console_errors if "401" not in e and "Unauthorized" not in e]
                assert not unexpected_console, unexpected_console[:3]
            finally:
                browser.close()
    finally:
        try:
            run_coro(runtime.close_all(TENANT), timeout=10)
        except Exception:
            pass
        try:
            server.should_exit = True
            thread.join(timeout=8)
        except Exception:
            pass
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass
