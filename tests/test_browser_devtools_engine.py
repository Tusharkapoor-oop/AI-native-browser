"""Tests for WebLens' zero-Playwright live engine (``browser_backend="devtools"``).

Two layers:

* **Unit tests** never start a browser. They pin the policy decisions that sit
  in front of the network - scheme/userinfo checks, the destination policy, the
  session allowlist, the static-asset boundary, the ad/tracker filter - plus
  the attitude of every failure path (fail closed) and the small helpers.
* **Live tests** drive a real Chrome/Chromium/Edge that the engine launched
  itself over a stdlib WebSocket. They use a loopback HTTP server only, and
  skip (never fake green) when no browser binary is installed.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from weblens.browser.devtools import CDPError, find_browser
from weblens.browser.devtools_engine import _READ_DOCUMENT_JS, DevToolsEngine, DevToolsPage, _key_payload
from weblens.browser.engine import ActionKind, PageObservation
from weblens.config import Settings
from weblens.errors import BlockedURLError, BrowserDomainBlocked, BrowserError, BrowserStaleElement

# --- helpers -----------------------------------------------------------------


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class _FakeConn:
    """Records CDP commands so policy tests need no browser."""

    def __init__(self) -> None:
        self.closed = False
        self.sent: list[tuple[str, dict[str, Any] | None, str | None]] = []

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.sent.append((method, params, session_id))
        return {}

    def add_handler(self, _method: str, _handler: Any) -> Callable[[], None]:
        return lambda: None


class _ScriptedConn(_FakeConn):
    """Fake connection that answers chosen CDP methods and can fail on demand."""

    def __init__(self, responses: dict[str, Any] | None = None, errors: set[str] | None = None) -> None:
        super().__init__()
        self.responses = responses or {}
        self.errors = errors or set()

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        await super().send(method, params, session_id=session_id, timeout=timeout)
        if method in self.errors:
            raise BrowserError(f"{method} exploded", code=None)
        return self.responses.get(method, {})


def _unit_engine(tmp_path: Path | None = None, **overrides: Any) -> DevToolsEngine:
    values: dict[str, Any] = {"browser_adblock_enabled": False, "browser_settle_timeout_s": 0.0}
    if tmp_path is not None:
        values["browser_temp_dir"] = str(tmp_path)
    values.update(overrides)
    return DevToolsEngine(Settings(**values))


def _page(
    engine: DevToolsEngine, *, allowed: list[str] | None = None, url: str = "https://example.com/"
) -> DevToolsPage:
    page = DevToolsPage(
        target_id="target-1",
        context_id="ctx-1",
        session_id="sess-1",
        allowed=list(allowed if allowed is not None else ["example.com"]),
        url=url,
        # A page handed out by ``new_page`` has already been navigated once.
        generation=1,
        document_id="doc-1",
    )
    engine._pages[page.session_id] = page
    engine._targets[page.target_id] = page
    return page


# --- unit tests: capabilities and diagnostics --------------------------------


def test_capabilities_report_an_owned_engine_without_playwright(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path)
    caps = engine.capabilities()
    assert caps["name"] == "devtools"
    assert caps["engine"] == "devtools"
    assert caps["playwright"] is False
    assert caps["rendered"] is True
    assert caps["interactive"] is True
    assert caps["screenshot"] is True
    assert caps["pdf"] is True
    assert caps["cookies"] is True
    assert caps["executable"] == ""
    assert "Fetch" in str(caps["network_isolation"])


def test_adblock_metrics_track_only_filtered_requests(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path, browser_adblock_enabled=True)
    assert engine.adblock_metrics() == {
        "checked": 0,
        "blocked": 0,
        "sources": {},
        "blocked_hosts": {},
        "blocked_samples": [],
    }
    engine._record_adblock("https://ads.example.com/pixel.gif?token=abc123", "host", blocked=False)
    assert engine.adblock_metrics()["checked"] == 1
    assert engine.adblock_metrics()["blocked"] == 0
    engine._record_adblock("https://ads.example.com/pixel.gif?token=abc123", "host", blocked=True)
    engine._record_adblock("https://tracker.example.org/t.js", "rule", blocked=True)
    metrics = engine.adblock_metrics()
    assert metrics["checked"] == 3
    assert metrics["blocked"] == 2
    assert metrics["sources"] == {"host": 1, "rule": 1}
    assert metrics["blocked_hosts"] == {"ads.example.com": 1, "tracker.example.org": 1}
    assert len(metrics["blocked_samples"]) == 2
    # Redacted samples never leak bearer credentials from the query string.
    assert all("abc123" not in sample for sample in metrics["blocked_samples"])
    assert any("REDACTED" in sample for sample in metrics["blocked_samples"])


def test_adblock_metric_maps_are_capped(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path, browser_adblock_enabled=True)
    for index in range(520):
        engine._record_adblock(f"https://h{index}.example.com/ad.js", "host", blocked=True)
    metrics = engine.adblock_metrics()
    assert len(metrics["blocked_hosts"]) == 500
    assert len(metrics["blocked_samples"]) == 100
    assert metrics["blocked"] == 520


# --- unit tests: the network boundary ----------------------------------------


def test_request_policy_allows_allowlisted_dynamic_requests(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path)
    _page(engine)
    assert engine._request_allowed("https://example.com/app.js", "Script", "sess-1") is True
    assert engine._request_allowed("https://sub.example.com/api", "Fetch", "sess-1") is True


def test_request_policy_refuses_unknown_sessions_and_bad_urls(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path)
    _page(engine)
    assert engine._request_allowed("https://example.com/app.js", "Script", "not-a-session") is False
    assert engine._request_allowed("ftp://example.com/file.js", "Script", "sess-1") is False
    assert engine._request_allowed("file:///etc/passwd", "Document", "sess-1") is False
    assert engine._request_allowed("https://user:pass@example.com/", "Document", "sess-1") is False
    assert engine._request_allowed("https://evil.test/app.js", "Script", "sess-1") is False
    assert engine._request_allowed("https://example.com.evil.test/app.js", "Script", "sess-1") is False


def test_request_policy_aborts_static_assets_before_the_filter(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path, browser_adblock_enabled=True)
    _page(engine)
    for cdp_type in ("Image", "Media", "Font", "Stylesheet"):
        assert engine._request_allowed("https://example.com/asset.bin", cdp_type, "sess-1") is False
    # The static boundary never consults the filter, so counters stay at zero.
    assert engine.adblock_metrics()["checked"] == 0


def test_request_policy_applies_the_destination_policy(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path, allow_private_networks=False)
    _page(engine, allowed=["127.0.0.1", "169.254.169.254"], url="http://127.0.0.1/")
    with pytest.raises(BlockedURLError):
        engine._request_allowed("http://127.0.0.1/", "Document", "sess-1")
    # Cloud metadata is refused even when private networks are allowed.
    permissive = _unit_engine(tmp_path, allow_private_networks=True)
    _page(permissive, allowed=["169.254.169.254"], url="http://169.254.169.254/")
    with pytest.raises(BlockedURLError):
        permissive._request_allowed("http://169.254.169.254/latest/meta-data/", "Document", "sess-1")


def test_request_policy_consults_the_adblock_filter(tmp_path: Path) -> None:
    filter_list = tmp_path / "filters.txt"
    filter_list.write_text(
        "\n".join(
            [
                "! unit test list",
                "||example.com/ads/$domain=example.com,script",
                "/ads/beacon$domain=example.com,xmlhttprequest",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    engine = _unit_engine(tmp_path, browser_adblock_enabled=True, browser_adblock_filter_lists=str(filter_list))
    _page(engine)
    assert engine._request_allowed("https://example.com/ads/tracker.js", "Script", "sess-1") is False
    assert engine._request_allowed("https://example.com/ads/beacon", "XHR", "sess-1") is False
    assert engine._request_allowed("https://example.com/app.js", "Script", "sess-1") is True
    metrics = engine.adblock_metrics()
    assert metrics["checked"] == 3
    assert metrics["blocked"] == 2
    assert metrics["blocked_hosts"] == {"example.com": 2}


def test_on_request_paused_continues_allowed_requests_and_fails_closed(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        conn = _FakeConn()
        engine._conn = conn  # type: ignore[assignment]
        page = _page(engine)
        await engine._on_request_paused(
            {
                "requestId": "r1",
                "resourceType": "Script",
                "request": {"url": "https://example.com/app.js"},
            },
            page.session_id,
        )
        assert conn.sent == [
            ("Fetch.continueRequest", {"requestId": "r1"}, "sess-1"),
        ]
        conn.sent.clear()

        # Off-allowlist main-frame hop: fail closed and remember the target.
        await engine._on_request_paused(
            {
                "requestId": "r2",
                "resourceType": "Document",
                "request": {"url": "https://evil.test/landing"},
            },
            page.session_id,
        )
        assert conn.sent == [
            (
                "Fetch.failRequest",
                {"requestId": "r2", "errorReason": "BlockedByClient"},
                "sess-1",
            )
        ]
        assert page.blocked_navigation == "https://evil.test/landing"
        conn.sent.clear()

        # Policy rejection (loopback without opt-in) is also a fail-closed abort.
        await engine._on_request_paused(
            {
                "requestId": "r3",
                "resourceType": "Fetch",
                "request": {"url": "http://127.0.0.1:9000/data"},
            },
            page.session_id,
        )
        assert conn.sent[0][0] == "Fetch.failRequest"
        conn.sent.clear()

        # Unknown session, missing requestId and a closed connection are inert.
        await engine._on_request_paused(
            {"requestId": "r4", "resourceType": "Script", "request": {"url": "https://example.com/x.js"}},
            "ghost-session",
        )
        assert conn.sent[0][0] == "Fetch.failRequest"
        conn.sent.clear()
        await engine._on_request_paused(
            {"resourceType": "Script", "request": {"url": "https://example.com/x.js"}}, "sess-1"
        )
        assert conn.sent == []
        engine._conn = None
        await engine._on_request_paused(
            {"requestId": "r5", "resourceType": "Script", "request": {"url": "https://example.com/x.js"}},
            "sess-1",
        )
        assert conn.sent == []

    _run(scenario())


def test_on_target_created_closes_popups_opened_by_a_session(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        conn = _FakeConn()
        engine._conn = conn  # type: ignore[assignment]
        page = _page(engine)
        await engine._on_target_created(
            {"targetInfo": {"targetId": "popup-1", "openerId": page.target_id, "type": "page"}},
            "",
        )
        assert conn.sent == [("Target.closeTarget", {"targetId": "popup-1"}, None)]
        conn.sent.clear()
        await engine._on_target_created(
            {"targetInfo": {"targetId": "popup-2", "openerId": "someone-else", "type": "page"}},
            "",
        )
        await engine._on_target_created({"targetInfo": {"targetId": "popup-3"}}, "")
        await engine._on_target_created({"targetInfo": "not-a-dict"}, "")
        assert conn.sent == []
        engine._conn = None
        await engine._on_target_created(
            {"targetInfo": {"targetId": "popup-4", "openerId": page.target_id}},
            "",
        )

    _run(scenario())


def test_on_frame_navigated_tracks_main_frame_url_only(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, url="https://example.com/start")
        await engine._on_frame_navigated({"frame": {"url": "https://example.com/next"}}, page.session_id)
        assert page.url == "https://example.com/next"
        # Committing a document is not an observation: the generation waits for
        # ``observe`` to reconcile it with ``accounted_url``.
        assert page.generation == 1
        assert page.accounted_url == ""
        # Sub-frames, unknown sessions and malformed events are ignored.
        await engine._on_frame_navigated(
            {"frame": {"url": "https://ads.example.com/", "parentId": "parent"}}, page.session_id
        )
        await engine._on_frame_navigated({"frame": {"url": "https://evil.test/"}}, "ghost")
        await engine._on_frame_navigated({"frame": "not-a-dict"}, page.session_id)
        await engine._on_frame_navigated({"frame": {"url": ""}}, page.session_id)
        assert page.url == "https://example.com/next"
        await engine.close()

    _run(scenario())


def test_blocked_navigation_error_distinguishes_allowlist_from_filter(tmp_path: Path) -> None:
    engine = _unit_engine(tmp_path)
    page = _page(engine)
    error = engine._blocked_navigation_error(page, "https://evil.test/landing")
    assert isinstance(error, BrowserDomainBlocked)
    assert "evil.test" in str(error)
    filtered = engine._blocked_navigation_error(page, "https://example.com/ads/tracker.js")
    assert isinstance(filtered, BrowserError)
    assert not isinstance(filtered, BrowserDomainBlocked)


# --- unit tests: lifecycle and helpers ---------------------------------------


def test_ensure_reports_a_missing_browser_and_reuses_an_open_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        monkeypatch.setattr("weblens.browser.devtools_engine.find_browser", lambda _explicit="": None)
        with pytest.raises(BrowserError, match="no Chrome, Chromium or Edge binary found"):
            await engine._ensure()
        fake = _FakeConn()
        engine._conn = fake  # type: ignore[assignment]
        assert await engine._ensure() is fake
        engine._conn = None
        engine._proc = None
        engine._proxy = None
        await engine.close()

    _run(scenario())


def test_optional_capabilities_are_inert_without_a_connection(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        assert await engine.screenshot(page) is None
        assert await engine.pdf(page) is None
        assert await engine.cookies(page) == []
        assert await engine.reveal(page) is False
        assert engine.reveal  # attribute exists
        with pytest.raises(BrowserError, match="connection is not open"):
            engine._require_conn()
        await engine.close_page(page)
        assert page.closed is True
        assert page.session_id not in engine._pages
        assert page.target_id not in engine._targets
        await engine.close()

    _run(scenario())


def test_close_page_and_close_release_the_browser_side_state(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        conn = _FakeConn()
        engine._conn = conn  # type: ignore[assignment]
        page = _page(engine)
        await engine.close_page(page)
        assert conn.sent == [
            ("Target.closeTarget", {"targetId": "target-1"}, None),
            ("Target.disposeBrowserContext", {"browserContextId": "ctx-1"}, None),
        ]
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_page_helpers_map_keys_and_clamp_waits() -> None:
    assert _key_payload("Enter")[:3] == ("Enter", "Enter", 13)
    assert _key_payload("return")[:3] == ("Enter", "Enter", 13)
    assert _key_payload("Tab")[:3] == ("Tab", "Tab", 9)
    assert _key_payload("Escape")[:3] == ("Escape", "Escape", 27)
    assert _key_payload("ArrowDown")[:3] == ("ArrowDown", "ArrowDown", 40)
    assert _key_payload(" ")[:3] == (" ", "Space", 32)
    assert _key_payload("a")[:3] == ("a", "KeyA", 65)
    assert _key_payload("7")[:3] == ("7", "Digit7", 55)
    assert _key_payload("?")[:3] == ("?", "", 63)
    assert _key_payload("MediaPlayPause")[:3] == ("MediaPlayPause", "", 0)

    assert DevToolsEngine._wait_ms("500") == 500
    assert DevToolsEngine._wait_ms("999999") == 10000
    assert DevToolsEngine._wait_ms("-5") == 0
    assert DevToolsEngine._wait_ms("") == 1000
    assert DevToolsEngine._wait_ms("not-a-number") == 1000


def test_evaluate_surfaces_script_errors_and_reads_values(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)

        class _EvalConn(_FakeConn):
            def __init__(self, response: dict[str, Any]) -> None:
                super().__init__()
                self.response = response

            async def send(self, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
                await super().send(method, params, **kwargs)
                return self.response

        page = _page(engine)
        engine._conn = _EvalConn({"result": {"type": "number", "value": 5}})  # type: ignore[assignment]
        assert await engine._evaluate(page, "2 + 3") == 5
        engine._conn = _EvalConn({"result": {"subtype": "error", "description": "TypeError: nope"}})  # type: ignore[assignment]
        with pytest.raises(BrowserError, match="TypeError"):
            await engine._evaluate(page, "nope")
        engine._conn = _EvalConn({"exceptionDetails": {"text": "Uncaught"}})  # type: ignore[assignment]
        with pytest.raises(BrowserError, match="page script failed"):
            await engine._evaluate(page, "boom()")
        engine._conn = _EvalConn({})  # type: ignore[assignment]
        assert await engine._evaluate(page, "undefined") is None
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_observe_uses_the_same_snapshot_challenge_and_generation_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, url="https://example.com/start")
        page.html = (
            "<html><head><title>Just a moment...</title></head>"
            "<body><h1>Please verify you are human. Complete the CAPTCHA to continue.</h1>"
            "<a id='why' href='/why'>Why?</a></body></html>"
        )
        observation = await engine.observe(page, max_chars=2000)
        assert isinstance(observation, PageObservation)
        assert observation.challenge is True
        assert observation.challenge_vendor == "cloudflare"
        assert observation.rendered is True
        assert observation.dom_hash
        assert observation.generation == 1
        assert "verify you are human" in observation.text.lower()

        # A URL change outside ``navigate`` (click, form post, script redirect)
        # advances the generation so stale element references are rejected.
        async def moved(_page: DevToolsPage) -> str:
            return "https://example.com/after"

        monkeypatch.setattr(engine, "_current_url", moved)
        page.html = "<html><head><title>After</title></head><body><p>Next document</p></body></html>"
        moved_observation = await engine.observe(page, max_chars=500)
        assert moved_observation.generation == 2
        assert moved_observation.document_id == "doc-2"
        assert moved_observation.challenge is False
        assert "next document" in moved_observation.text.lower()
        await engine.close()

    _run(scenario())


def test_extract_and_content_fall_back_to_the_last_html_without_a_connection(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, url="https://example.com/article")
        page.html = "<html><body><article><h1>Headline</h1><a id='more' href='/more'>More</a></article></body></html>"
        assert "Headline" in await engine.content(page)
        result = await engine.extract(
            page,
            {
                "fields": [
                    {"name": "heading", "selector": "h1"},
                    {"name": "more", "selector": "#more", "attr": "href", "absolute": True},
                ]
            },
        )
        assert result["status"] == "ok"
        assert result["count"] == 1
        record = result["records"][0]
        assert record["heading"] == "Headline"
        assert record["more"] == "https://example.com/more"
        await engine.close()

    _run(scenario())


def test_navigate_checks_policy_before_touching_the_browser(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path, allow_private_networks=False)
        page = _page(engine)
        with pytest.raises(BlockedURLError):
            await engine.navigate(page, "http://127.0.0.1:8080/secret")
        with pytest.raises(BlockedURLError):
            await engine.navigate(page, "file:///etc/passwd")
        await engine.close()

    _run(scenario())


def test_act_read_only_kinds_and_wait_need_no_browser(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        for kind in (ActionKind.READ, ActionKind.EXTRACT, ActionKind.SCREENSHOT):
            await engine.act(page, kind)
        await engine.act(page, ActionKind.WAIT, value="0")
        assert await engine._resolve_target(page, "#already-a-selector") == "#already-a-selector"
        with pytest.raises(BrowserError, match="connection is not open"):
            await engine.act(page, ActionKind.EVALUATE, value="1 + 1")
        await engine.close()

    _run(scenario())


def test_apply_identity_switches_user_agent_locale_and_client_hints(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        conn = _FakeConn()
        page = _page(engine)
        await engine._apply_identity(conn, page)  # type: ignore[arg-type]
        methods = [entry[0] for entry in conn.sent]
        assert "Emulation.setUserAgentOverride" in methods
        assert "Network.setExtraHTTPHeaders" in methods
        ua_params = next(params for method, params, _sid in conn.sent if method == "Emulation.setUserAgentOverride")
        assert ua_params and ua_params["userAgent"]
        assert ua_params["acceptLanguage"] == "en-US"
        assert ua_params["platform"] in {"Win32", "MacIntel", "Linux x86_64"}
        header_params = next(params for method, params, _sid in conn.sent if method == "Network.setExtraHTTPHeaders")
        assert header_params
        headers = header_params["headers"]
        assert "Accept-Language" in headers
        assert "sec-ch-ua" in headers
        await engine.close()

    _run(scenario())


def test_optional_capabilities_round_trip_and_fail_soft(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        png = base64.b64encode(b"\x89PNG\r\n").decode()
        pdf = base64.b64encode(b"%PDF-1.4").decode()
        engine._conn = _ScriptedConn(  # type: ignore[assignment]
            {
                "Page.captureScreenshot": {"data": png},
                "Page.printToPDF": {"data": pdf},
                "Network.getCookies": {"cookies": [{"name": "sid", "value": "1"}, "junk"]},
            }
        )
        assert await engine.screenshot(page) == b"\x89PNG\r\n"
        assert await engine.pdf(page) == b"%PDF-1.4"
        assert await engine.cookies(page) == [{"name": "sid", "value": "1"}]

        # Empty payloads and CDP errors are "not available", never fake data.
        engine._conn = _ScriptedConn(  # type: ignore[assignment]
            errors={"Page.captureScreenshot", "Page.printToPDF", "Network.getCookies"}
        )
        assert await engine.screenshot(page) is None
        assert await engine.pdf(page) is None
        assert await engine.cookies(page) == []
        engine._conn = _ScriptedConn(  # type: ignore[assignment]
            {"Page.captureScreenshot": {}, "Page.printToPDF": {"data": ""}, "Network.getCookies": {}}
        )
        assert await engine.screenshot(page) is None
        assert await engine.pdf(page) is None
        assert await engine.cookies(page) == []

        # A visible window has no print layout, and reveal activates its tab.
        engine._visible = True
        engine._conn = _ScriptedConn({"Target.activateTarget": {}})  # type: ignore[assignment]
        assert await engine.pdf(page) is None
        assert await engine.reveal(page) is True
        assert engine._conn.sent == [("Target.activateTarget", {"targetId": "target-1"}, None)]
        engine._conn = _ScriptedConn(errors={"Target.activateTarget"})  # type: ignore[assignment]
        assert await engine.reveal(page) is False
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_ensure_stops_the_process_when_launch_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        monkeypatch.setattr("weblens.browser.devtools_engine.find_browser", lambda _explicit="": "/bin/chrome")

        async def failing_launch(*_args: Any, **_kwargs: Any) -> Any:
            raise CDPError("browser exited before DevTools was ready")

        monkeypatch.setattr("weblens.browser.devtools_engine.launch_chromium", failing_launch)
        with pytest.raises(CDPError, match="exited before"):
            await engine._ensure()
        assert engine._conn is None
        assert engine._proc is None
        assert engine._proxy is None
        await engine.close()

    _run(scenario())


def test_new_page_cleans_up_when_the_browser_refuses_a_session(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        conn = _ScriptedConn(
            {
                "Target.createBrowserContext": {"browserContextId": "ctx-9"},
                "Target.createTarget": {"targetId": "target-9"},
                "Target.attachToTarget": {},
            }
        )
        engine._conn = conn  # type: ignore[assignment]
        with pytest.raises(BrowserError, match="refused to create an isolated page"):
            await engine.new_page(allowed_domains=["example.com"])
        assert [entry[0] for entry in conn.sent] == [
            "Target.createBrowserContext",
            "Target.createTarget",
            "Target.attachToTarget",
            "Target.closeTarget",
            "Target.disposeBrowserContext",
        ]
        assert engine._pages == {}
        assert engine._targets == {}
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_act_reports_stale_and_invalid_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)

        async def missing(_page: DevToolsPage, _expression: str, **_kwargs: Any) -> Any:
            return "missing"

        monkeypatch.setattr(engine, "_evaluate", missing)
        with pytest.raises(BrowserStaleElement, match="not present"):
            await engine.act(page, ActionKind.TYPE, node="#q", value="x")
        with pytest.raises(BrowserStaleElement, match="not present"):
            await engine.act(page, ActionKind.SELECT, node="#s", value="a")

        async def no_option(_page: DevToolsPage, _expression: str, **_kwargs: Any) -> Any:
            return "no-option"

        monkeypatch.setattr(engine, "_evaluate", no_option)
        with pytest.raises(BrowserError, match="no select option matches"):
            await engine.act(page, ActionKind.SELECT, node="#s", value="a")

        async def not_a_select(_page: DevToolsPage, _expression: str, **_kwargs: Any) -> Any:
            return "not-select"

        monkeypatch.setattr(engine, "_evaluate", not_a_select)
        with pytest.raises(BrowserError, match="not a <select>"):
            await engine.act(page, ActionKind.SELECT, node="#s", value="a")

        async def unfocused(_page: DevToolsPage, _expression: str, **_kwargs: Any) -> Any:
            return False

        monkeypatch.setattr(engine, "_evaluate", unfocused)
        with pytest.raises(BrowserStaleElement, match="not present"):
            await engine.act(page, ActionKind.PRESS, node="#q", value="Enter")
        with pytest.raises(BrowserStaleElement, match="not present"):
            await engine.act(page, ActionKind.SUBMIT, node="#form")
        await engine.close()

    _run(scenario())


def test_require_box_reports_missing_hidden_and_disabled_elements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        cases: list[tuple[dict[str, Any] | None, str]] = [
            (None, "not present"),
            ({"visible": False}, "not visible"),
            ({"visible": True, "disabled": True}, "disabled"),
        ]
        for box, match in cases:

            async def fake_box(_page: DevToolsPage, _selector: str, answer: Any = box) -> Any:
                return answer

            monkeypatch.setattr(engine, "_element_box", fake_box)
            with pytest.raises(BrowserError, match=match):
                await engine._require_box(page, "#q")
        delattr(engine, "_element_box")

        async def failing_evaluate(_page: DevToolsPage, _expression: str, **_kwargs: Any) -> Any:
            raise BrowserError("page script failed", code=None)

        monkeypatch.setattr(engine, "_evaluate", failing_evaluate)
        assert await engine._element_box(page, "#q") is None
        await engine.close()

    _run(scenario())


def test_await_navigation_surfaces_cdp_navigation_errors(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, allowed=["example.com"])
        conn = _ScriptedConn({"Page.navigate": {"errorText": "net::ERR_NAME_NOT_RESOLVED"}})
        engine._conn = conn  # type: ignore[assignment]
        with pytest.raises(BrowserError, match="navigation failed: net::ERR_NAME_NOT_RESOLVED"):
            await engine._await_navigation(page, "https://example.com/")
        # A refused hop is reported as the governed violation it is.
        page.blocked_navigation = "https://evil.test/landing"
        with pytest.raises(BrowserDomainBlocked, match="evil.test"):
            await engine._await_navigation(page, "https://example.com/")
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_navigate_reports_refused_redirects_as_domain_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        engine._conn = _ScriptedConn()  # type: ignore[assignment]
        page = _page(engine, allowed=["example.com"], url="https://example.com/start")

        async def blocked_hop(_page: DevToolsPage, _url: str) -> dict[str, Any]:
            _page.blocked_navigation = "https://evil.test/landing"
            return {}

        async def error_page(_page: DevToolsPage) -> str:
            return "chrome-error://chromewebdata/"

        monkeypatch.setattr(engine, "_await_navigation", blocked_hop)
        monkeypatch.setattr(engine, "_current_url", error_page)
        with pytest.raises(BrowserDomainBlocked, match="evil.test"):
            await engine.navigate(page, "https://example.com/start")
        assert page.blocked_navigation == ""

        async def clean_hop(_page: DevToolsPage, _url: str) -> dict[str, Any]:
            return {}

        async def offsite(_page: DevToolsPage) -> str:
            return "https://evil.test/"

        monkeypatch.setattr(engine, "_await_navigation", clean_hop)
        monkeypatch.setattr(engine, "_current_url", offsite)
        with pytest.raises(BrowserDomainBlocked, match="evil.test"):
            await engine.navigate(page, "https://example.com/start")
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_press_key_dispatches_key_down_and_key_up(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        conn = _ScriptedConn()
        engine._conn = conn  # type: ignore[assignment]
        page = _page(engine)
        await engine._press_key(page, "Enter")
        assert [entry[0] for entry in conn.sent] == ["Input.dispatchKeyEvent", "Input.dispatchKeyEvent"]
        down = conn.sent[0][1] or {}
        up = conn.sent[1][1] or {}
        assert down["type"] == "keyDown"
        assert down["key"] == "Enter"
        assert down["text"] == "\r"
        assert up["type"] == "keyUp"
        assert up["key"] == "Enter"
        conn.sent.clear()
        await engine._press_key(page, "Tab")
        first = conn.sent[0][1] or {}
        assert first["type"] == "rawKeyDown"
        assert first["key"] == "Tab"
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_enforce_landing_and_resolve_target_guard_stale_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, allowed=["example.com"], url="https://example.com/start")

        async def offsite(_page: DevToolsPage) -> str:
            return "https://evil.test/"

        monkeypatch.setattr(engine, "_current_url", offsite)
        with pytest.raises(BrowserDomainBlocked, match="evil.test"):
            await engine._enforce_landing(page)

        async def failing_observe(_page: DevToolsPage, *, max_chars: int = 8000) -> PageObservation:
            raise BrowserError("observation failed", code=None)

        monkeypatch.setattr(engine, "observe", failing_observe)
        assert await engine._resolve_target(page, "e2") == "e2"

        async def empty_observe(_page: DevToolsPage, *, max_chars: int = 8000) -> PageObservation:
            return PageObservation(url=page.url, elements=[])

        monkeypatch.setattr(engine, "observe", empty_observe)
        with pytest.raises(BrowserStaleElement, match="e2"):
            await engine._resolve_target(page, "e2")
        await engine.close()

    _run(scenario())


def test_act_delegates_navigation_history_and_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        calls: list[tuple[str, Any]] = []

        async def fake_navigate(_page: DevToolsPage, url: str) -> None:
            calls.append(("navigate", url))

        async def fake_history(_page: DevToolsPage, *, back: bool) -> None:
            calls.append(("history", back))

        async def fake_reload(_page: DevToolsPage) -> None:
            calls.append(("reload", None))

        monkeypatch.setattr(engine, "navigate", fake_navigate)
        monkeypatch.setattr(engine, "_history", fake_history)
        monkeypatch.setattr(engine, "_reload", fake_reload)
        await engine.act(page, ActionKind.NAVIGATE, value="https://example.com/next")
        await engine.act(page, ActionKind.FORWARD)
        await engine.act(page, ActionKind.RELOAD)
        assert calls == [
            ("navigate", "https://example.com/next"),
            ("history", False),
            ("reload", None),
        ]
        await engine.close()

    _run(scenario())


def test_parse_helpers_tolerate_malformed_urls(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        broken = "http://[::1"
        error = engine._blocked_navigation_error(page, broken)
        assert isinstance(error, BrowserError)
        assert not isinstance(error, BrowserDomainBlocked)
        # ``_apply_site_cosmetic`` ignores a URL urlsplit cannot parse.
        engine.adblock_enabled = True
        await engine._apply_site_cosmetic(page, broken)
        await engine.close()

    _run(scenario())


def test_settle_returns_immediately_for_zero_timeout_or_unreadable_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path, browser_settle_timeout_s=0.0)
        page = _page(engine)
        await engine._settle(page)

        engine.s.browser_settle_timeout_s = 5.0

        async def bad_probe(_page: DevToolsPage, _expression: str, **_kwargs: Any) -> Any:
            return "not-a-list"

        monkeypatch.setattr(engine, "_evaluate", bad_probe)
        await asyncio.wait_for(engine._settle(page), 2.0)
        await engine.close()

    _run(scenario())


class _EventConn(_FakeConn):
    """Fake connection that keeps event handlers so tests can emit CDP events."""

    def __init__(self, ready_state: str = "complete", url: str = "https://example.com/") -> None:
        super().__init__()
        self.handlers: dict[str, list[Any]] = {}
        self.ready_state = ready_state
        self.url = url

    def add_handler(self, method: str, handler: Any) -> Callable[[], None]:
        bucket = self.handlers.setdefault(method, [])
        bucket.append(handler)

        def _remove() -> None:
            if handler in bucket:
                bucket.remove(handler)

        return _remove

    def emit(self, method: str, params: dict[str, Any] | None = None, session_id: str = "") -> None:
        for handler in list(self.handlers.get(method, [])):
            handler(params or {}, session_id)

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        await super().send(method, params, session_id=session_id, timeout=timeout)
        if method == "Runtime.evaluate":
            expression = str((params or {}).get("expression") or "")
            if expression == "location.href":
                return {"result": {"type": "string", "value": self.url}}
            if expression == "document.readyState":
                return {"result": {"type": "string", "value": self.ready_state}}
        return {}


def test_arm_navigation_start_ignores_subframes_and_other_sessions(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        conn = _EventConn()
        engine._conn = conn  # type: ignore[assignment]
        future, remove = engine._arm_navigation_start(page)
        # Sub-frame loads and other sessions' events are not this page's navigation.
        conn.emit("Page.frameRequestedNavigation", {"frameId": "child-frame"}, page.session_id)
        conn.emit("Page.frameStartedLoading", {"frameId": page.target_id}, "other-session")
        assert not future.done()
        conn.emit("Page.frameStartedLoading", {"frameId": page.target_id}, page.session_id)
        assert future.done()
        # A late request for the same page cannot resolve the future twice.
        conn.emit("Page.frameRequestedNavigation", {"frameId": page.target_id}, page.session_id)
        remove()
        assert conn.handlers["Page.frameStartedLoading"] == []
        assert conn.handlers["Page.frameRequestedNavigation"] == []
        engine._conn = None
        with pytest.raises(BrowserError, match="not open"):
            engine._arm_navigation_start(page)
        await engine.close()

    _run(scenario())


def test_after_action_waits_for_a_navigation_requested_by_the_click(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path, browser_timeout_s=5.0)
        page = _page(engine)
        conn = _EventConn()
        engine._conn = conn  # type: ignore[assignment]

        async def click() -> None:
            conn.emit(
                "Page.frameRequestedNavigation",
                {"frameId": page.target_id, "url": "https://example.com/next"},
                page.session_id,
            )

        task = asyncio.create_task(engine._after_action(page, click))
        await asyncio.sleep(0.05)
        # The click opened a navigation: the action must not return until the
        # document has committed and loaded.
        assert not task.done()
        conn.emit("Page.loadEventFired", {}, page.session_id)
        await asyncio.wait_for(task, 2.0)
        assert conn.handlers["Page.loadEventFired"] == []
        assert conn.handlers["Page.frameRequestedNavigation"] == []
        assert conn.handlers["Page.frameStartedLoading"] == []
        await engine.close()

    _run(scenario())


def test_after_action_returns_after_a_short_grace_without_a_navigation(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path, browser_timeout_s=5.0)
        page = _page(engine)
        conn = _EventConn()
        engine._conn = conn  # type: ignore[assignment]
        clicks = 0

        async def click() -> None:
            nonlocal clicks
            clicks += 1

        started = time.monotonic()
        await asyncio.wait_for(engine._after_action(page, click), 2.0)
        elapsed = time.monotonic() - started
        assert clicks == 1
        assert elapsed < 1.0
        assert conn.handlers["Page.loadEventFired"] == []
        assert conn.handlers["Page.frameRequestedNavigation"] == []
        await engine.close()

    _run(scenario())


def test_wait_document_ready_polls_through_a_context_swap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine)
        conn = _EventConn()
        engine._conn = conn  # type: ignore[assignment]
        calls: list[str] = []
        original_send = conn.send

        async def send(
            method: str,
            params: dict[str, Any] | None = None,
            *,
            session_id: str | None = None,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            expression = str((params or {}).get("expression") or "")
            if method == "Runtime.evaluate" and expression == "document.readyState":
                calls.append(expression)
                if len(calls) == 1:
                    # The old execution context is being replaced.
                    raise BrowserError("Execution context was destroyed", code=None)
                if len(calls) == 2:
                    return {"result": {"type": "string", "value": "loading"}}
                return {"result": {"type": "string", "value": "interactive"}}
            return await original_send(method, params, session_id=session_id, timeout=timeout)

        monkeypatch.setattr(conn, "send", send)
        await asyncio.wait_for(engine._wait_document_ready(page), 2.0)
        assert len(calls) == 3

        # A browser that cannot report a string state does not stall observe.
        async def no_state(_method: str, _params: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
            return {"result": {"value": None}}

        monkeypatch.setattr(conn, "send", no_state)
        started = time.monotonic()
        await asyncio.wait_for(engine._wait_document_ready(page), 2.0)
        assert time.monotonic() - started < 1.0
        await engine.close()

    _run(scenario())


class _ReadConn(_FakeConn):
    """Fake connection that scripts the combined document probe in order."""

    def __init__(self, reads: list[Any]) -> None:
        super().__init__()
        self.reads = list(reads)

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        await super().send(method, params, session_id=session_id, timeout=timeout)
        expression = str((params or {}).get("expression") or "")
        if method == "Runtime.evaluate" and expression == _READ_DOCUMENT_JS:
            item = self.reads.pop(0)
            if isinstance(item, Exception):
                raise item
            return {"result": {"type": "object", "value": item}}
        return {}


def test_observe_retries_until_the_committed_document_is_parsed(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, url="https://example.com/start")
        page.accounted_url = "https://example.com/start"
        second_html = (
            "<html><head><title>Second page</title></head><body><h1>Second page</h1><p>Landed body</p></body></html>"
        )
        conn = _ReadConn(
            [
                # The click committed /second between the previous page's
                # readiness check and the read: nothing is parsed yet.
                ["https://example.com/second", "loading", "", ""],
                BrowserError("Execution context was destroyed", code=None),
                ["https://example.com/second", "interactive", second_html, "Second page"],
                ["https://example.com/second", "complete", second_html, "Second page"],
            ]
        )
        engine._conn = conn  # type: ignore[assignment]
        observation = await asyncio.wait_for(engine.observe(page, max_chars=2000), 5.0)
        assert observation.url == "https://example.com/second"
        assert observation.title == "Second page"
        assert "landed body" in observation.text.lower()
        assert observation.generation == 2
        assert conn.reads == []
        engine._conn = None
        await engine.close()

    _run(scenario())


def test_observe_follows_a_second_navigation_that_commits_while_settling(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _unit_engine(tmp_path)
        page = _page(engine, url="https://example.com/start")
        page.accounted_url = "https://example.com/start"
        second_html = "<html><head><title>Second page</title></head><body><p>Second</p></body></html>"
        third_html = "<html><head><title>Third page</title></head><body><p>Third</p></body></html>"
        conn = _ReadConn(
            [
                ["https://example.com/second", "complete", second_html, "Second page"],
                # A script redirect committed while /second was settling.
                ["https://example.com/third", "complete", third_html, "Third page"],
                ["https://example.com/third", "complete", third_html, "Third page"],
            ]
        )
        engine._conn = conn  # type: ignore[assignment]
        observation = await asyncio.wait_for(engine.observe(page, max_chars=2000), 5.0)
        assert observation.url == "https://example.com/third"
        assert observation.title == "Third page"
        assert "third" in observation.text.lower()
        assert observation.generation == 3
        assert conn.reads == []
        engine._conn = None
        await engine.close()

    _run(scenario())


# --- live fixtures -----------------------------------------------------------

_BROWSER = find_browser()
live = pytest.mark.skipif(_BROWSER is None, reason="no local Chrome, Chromium or Edge binary installed")

PAGE_TEMPLATE = """<!doctype html>
<html><head><title>DevTools Engine</title></head>
<body>
<h1 id="heading">Headline</h1>
<p id="body-text">Body paragraph served by the loopback origin.</p>
<div id="generic-ad" class="generic-ad">Generic ad slot</div>
<input id="q" name="q" value="">
<button id="btn" type="button" onclick="document.getElementById('out').textContent='clicked ok'">Click</button>
<div id="out"></div>
<select id="sel"><option value="a">Alpha</option><option value="b">Beta</option></select>
<input id="chk" type="checkbox">
<form id="form" action="/echo" method="get">
  <input id="fname" name="fname" value="">
  <button id="send" type="submit">Send</button>
</form>
<a id="next" href="/second">Next</a>
<a id="bounce" href="/bounce">Bounce</a>
<a id="popup" href="/second" target="_blank">Popup</a>
<script src="/ads/tracker.js"></script>
<script src="/app.js"></script>
<script>fetch('/ads/beacon').catch(() => {});</script>
</body></html>
"""

SECOND_PAGE = b"""<!doctype html>
<html><head><title>Second page</title></head>
<body><h1>Second page</h1><a id="home" href="/">Home</a></body></html>
"""

CHALLENGE_PAGE = b"""<!doctype html>
<html><head><title>Just a moment...</title></head>
<body>Please verify you are human. Complete the CAPTCHA to continue.</body></html>
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
    hits: list[str] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        path, _, query = self.path.partition("?")
        type(self).hits.append(path)
        if path == "/echo":
            safe = query.replace("<", "&lt;")
            body = f"<html><head><title>Echo</title></head><body><h1>Echo</h1><p id='echo'>{safe}</p></body></html>"
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def origin() -> Iterator[tuple[str, type[_Handler]]]:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    handler = type(
        "H",
        (_Handler,),
        {
            "routes": {
                "/": (200, {"Content-Type": "text/html"}, PAGE_TEMPLATE.encode()),
                "/second": (200, {"Content-Type": "text/html"}, SECOND_PAGE),
                "/challenge": (200, {"Content-Type": "text/html"}, CHALLENGE_PAGE),
                "/bounce": (302, {"Location": f"http://localhost:{port}/second"}, b""),
                "/metadata": (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b""),
                "/offsite": (
                    200,
                    {"Content-Type": "text/html"},
                    (
                        "<html><body><p>offsite</p>"
                        f"<script src='http://localhost:{port}/offsite.js'></script></body></html>"
                    ).encode(),
                ),
                "/ads/tracker.js": (200, {"Content-Type": "application/javascript"}, b"window.__trackerLoaded = true;"),
                "/ads/beacon": (200, {"Content-Type": "text/plain"}, b"ok"),
                "/app.js": (200, {"Content-Type": "application/javascript"}, b"window.__appLoaded = true;"),
                "/img.png": (200, {"Content-Type": "image/png"}, b"not-a-real-png"),
            },
            "hits": [],
        },
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base, handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _live_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "browser_timeout_s": 15,
        "browser_settle_timeout_s": 0.6,
        "browser_temp_dir": str(tmp_path / "tmp"),
        "allow_private_networks": True,
        "browser_adblock_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


# --- live tests --------------------------------------------------------------


@live
def test_devtools_engine_drives_a_real_browser_end_to_end(origin: tuple[str, type[_Handler]], tmp_path: Path) -> None:
    base, _handler = origin

    async def go() -> dict[str, Any]:
        engine = DevToolsEngine(_live_settings(tmp_path))
        out: dict[str, Any] = {}
        try:
            page = await engine.new_page(allowed_domains=["127.0.0.1"])
            out["caps"] = engine.capabilities()
            await engine.navigate(page, base + "/")
            first = await engine.observe(page, max_chars=4000)
            out["first"] = first
            out["first_url"] = page.url
            out["first_html"] = await engine.content(page)

            await engine.act(page, ActionKind.TYPE, node="#q", value="abc")
            await engine.act(page, ActionKind.EVALUATE, value="document.getElementById('q').value")
            out["typed"] = page._weblens_last_eval
            out["typed_alias"] = page.last_eval

            await engine.act(page, ActionKind.CLICK, node="#btn")
            out["after_click"] = await engine.observe(page, max_chars=4000)

            await engine.act(page, ActionKind.SELECT, node="#sel", value="Beta")
            await engine.act(page, ActionKind.EVALUATE, value="document.getElementById('sel').value")
            out["selected_value"] = page._weblens_last_eval

            await engine.act(page, ActionKind.CHECK, node="#chk", value="true")
            await engine.act(page, ActionKind.EVALUATE, value="document.getElementById('chk').checked")
            out["checked"] = page._weblens_last_eval

            await engine.act(page, ActionKind.HOVER, node="#next")
            await engine.act(page, ActionKind.SCROLL, value="300")

            await engine.act(page, ActionKind.TYPE, node="#fname", value="Ada")
            await engine.act(page, ActionKind.CLICK, node="#send")
            await asyncio.sleep(0.2)
            out["form"] = await engine.observe(page, max_chars=4000)

            await engine.act(page, ActionKind.BACK)
            await asyncio.sleep(0.2)
            out["back"] = await engine.observe(page, max_chars=4000)

            await engine.act(page, ActionKind.CLICK, node="#next")
            await asyncio.sleep(0.2)
            second = await engine.observe(page, max_chars=4000)
            out["second"] = second

            await engine.act(page, ActionKind.RELOAD)
            await asyncio.sleep(0.2)
            out["reloaded"] = await engine.observe(page, max_chars=4000)

            out["extract"] = await engine.extract(
                page,
                {
                    "fields": [
                        {"name": "heading", "selector": "h1"},
                        {"name": "home", "selector": "#home", "attr": "href", "absolute": True},
                    ]
                },
            )
            out["html"] = await engine.content(page)
            out["screenshot"] = await engine.screenshot(page)
            out["pdf"] = await engine.pdf(page)
            out["cookies"] = await engine.cookies(page)
            out["reveal"] = await engine.reveal(page)
            out["generation_after"] = second.generation
            await engine.close_page(page)
            await engine.close()
        finally:
            await engine.close()
        return out

    out = _run(go())
    caps = out["caps"]
    assert caps["engine"] == "devtools"
    assert caps["playwright"] is False
    assert caps["executable"]

    first: PageObservation = out["first"]
    assert first.url == out["first_url"] == base + "/"
    assert first.title == "DevTools Engine"
    assert first.rendered is True
    assert first.challenge is False
    assert first.generation == 1
    assert first.document_id == "doc-1"
    assert "Body paragraph" in first.text
    # Headings live in the snapshot's heading list, not its reading text.
    assert "Headline" in out["first_html"]
    roles = {(e.get("role"), e.get("name")) for e in first.elements}
    assert ("button", "Click") in roles
    assert ("link", "Next") in roles
    assert any(e.get("role") == "textbox" for e in first.elements)

    assert out["typed"] == out["typed_alias"] == "abc"
    assert "clicked ok" in out["after_click"].text
    assert out["selected_value"] == "b"
    assert out["checked"] is True

    form: PageObservation = out["form"]
    assert "/echo" in form.url
    assert "Ada" in form.text or "Ada" in form.url
    assert form.generation == 2

    back: PageObservation = out["back"]
    assert back.url == base + "/"
    assert back.generation == 3

    second: PageObservation = out["second"]
    assert second.url == base + "/second", f"second observation url={second.url!r} back={out['back'].url!r}"
    assert second.title == "Second page", (
        f"url={second.url!r} title={second.title!r} generation={second.generation} text={second.text[:120]!r}"
    )
    assert second.generation == 4
    assert "Second page" in second.text

    reloaded: PageObservation = out["reloaded"]
    assert reloaded.url == base + "/second"
    assert reloaded.title == "Second page"

    extract = out["extract"]
    assert extract["status"] == "ok"
    assert extract["records"][0]["heading"] == "Second page"
    assert extract["records"][0]["home"] == base + "/"

    assert "Second page" in out["html"]
    screenshot = out["screenshot"]
    assert isinstance(screenshot, bytes) and screenshot[:4] == b"\x89PNG"
    pdf = out["pdf"]
    assert isinstance(pdf, bytes) and pdf[:4] == b"%PDF"
    assert isinstance(out["cookies"], list)
    assert out["reveal"] is False


@live
def test_devtools_engine_enforces_the_allowlist_on_redirects_and_subresources(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin

    async def go() -> None:
        engine = DevToolsEngine(_live_settings(tmp_path))
        try:
            page = await engine.new_page(allowed_domains=["127.0.0.1"])
            with pytest.raises(BrowserDomainBlocked, match="localhost"):
                await engine.navigate(page, base + "/bounce")
            await engine.navigate(page, base + "/")
            await engine.navigate(page, base + "/offsite")
            observation = await engine.observe(page, max_chars=2000)
            assert observation.url == base + "/offsite"
            with pytest.raises(BrowserDomainBlocked, match="169.254.169.254"):
                await engine.navigate(page, base + "/metadata")
        finally:
            await engine.close()

    _run(go())
    assert "/bounce" in handler.hits
    assert "/metadata" in handler.hits
    assert "/offsite" in handler.hits
    # The redirect targets and the cross-host script were stopped before any
    # connection: the loopback stand-ins for them were never requested.
    assert "/second" not in handler.hits
    assert "/offsite.js" not in handler.hits


@live
def test_devtools_engine_blocks_filtered_requests_and_hides_cosmetic_ads(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin
    filter_list = tmp_path / "devtools-filters.txt"
    filter_list.write_text(
        "\n".join(
            [
                "! devtools live test list",
                "||127.0.0.1/ads/$domain=127.0.0.1,script",
                "/ads/beacon$domain=127.0.0.1,xmlhttprequest",
                "##.generic-ad",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    async def go() -> dict[str, Any]:
        settings = _live_settings(
            tmp_path,
            browser_adblock_enabled=True,
            browser_adblock_filter_lists=str(filter_list),
        )
        engine = DevToolsEngine(settings)
        out: dict[str, Any] = {}
        try:
            page = await engine.new_page(allowed_domains=["127.0.0.1"])
            await engine.navigate(page, base + "/")
            await asyncio.sleep(0.4)
            out["tracker"] = await engine._evaluate(page, "typeof window.__trackerLoaded")
            out["app"] = await engine._evaluate(page, "typeof window.__appLoaded")
            out["ad_display"] = await engine._evaluate(
                page, "getComputedStyle(document.getElementById('generic-ad')).display"
            )
            out["metrics"] = engine.adblock_metrics()
        finally:
            await engine.close()
        return out

    out = _run(go())
    assert out["tracker"] == "undefined"
    assert out["app"] == "boolean"
    assert out["ad_display"] == "none"
    assert out["metrics"]["blocked"] >= 2
    assert out["metrics"]["checked"] >= 2
    assert "/ads/tracker.js" not in handler.hits
    assert "/ads/beacon" not in handler.hits
    assert "/app.js" in handler.hits


@live
def test_devtools_engine_reports_a_challenge_without_bypassing(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin

    async def go() -> tuple[bool, str]:
        engine = DevToolsEngine(_live_settings(tmp_path))
        try:
            page = await engine.new_page(allowed_domains=["127.0.0.1"])
            await engine.navigate(page, base + "/challenge")
            observation = await engine.observe(page, max_chars=2000)
            return observation.challenge, observation.challenge_vendor
        finally:
            await engine.close()

    challenge, vendor = _run(go())
    assert challenge is True
    assert vendor == "cloudflare"
    assert "/challenge" in handler.hits


@live
def test_devtools_engine_isolates_pages_and_closes_script_popups(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, _handler = origin

    async def go() -> dict[str, Any]:
        engine = DevToolsEngine(_live_settings(tmp_path))
        out: dict[str, Any] = {}
        try:
            first = await engine.new_page(allowed_domains=["127.0.0.1"])
            second = await engine.new_page(allowed_domains=["127.0.0.1"])
            out["contexts_differ"] = first.context_id != second.context_id

            await engine.navigate(first, base + "/")
            await engine._evaluate(first, "document.cookie = 'sid=abc; path=/'; document.cookie")
            await engine.navigate(second, base + "/")
            out["first_cookie"] = await engine._evaluate(first, "document.cookie")
            out["second_cookie"] = await engine._evaluate(second, "document.cookie")
            out["first_cookies"] = [c.get("name") for c in await engine.cookies(first)]
            out["second_cookies"] = [c.get("name") for c in await engine.cookies(second)]

            await engine.act(first, ActionKind.CLICK, node="#popup")
            conn = engine._require_conn()
            deadline = asyncio.get_running_loop().time() + 3.0
            extras: list[str] = []
            while asyncio.get_running_loop().time() < deadline:
                targets = await conn.send("Target.getTargets")
                extras = [
                    str(info.get("targetId"))
                    for info in targets.get("targetInfos", [])
                    if info.get("type") == "page"
                    and info.get("browserContextId") == first.context_id
                    and info.get("targetId") != first.target_id
                ]
                if not extras:
                    break
                await asyncio.sleep(0.1)
            out["popup_targets_left"] = extras
        finally:
            await engine.close()
        return out

    out = _run(go())
    assert out["contexts_differ"] is True
    assert "sid=abc" in out["first_cookie"]
    assert out["second_cookie"] == ""
    assert "sid" in out["first_cookies"]
    assert out["second_cookies"] == []
    assert out["popup_targets_left"] == []


@live
def test_devtools_engine_refuses_loopback_without_the_private_opt_in(
    origin: tuple[str, type[_Handler]], tmp_path: Path
) -> None:
    base, handler = origin

    async def go() -> None:
        engine = DevToolsEngine(_live_settings(tmp_path, allow_private_networks=False))
        try:
            page = await engine.new_page(allowed_domains=["127.0.0.1"])
            await engine.navigate(page, base + "/")
        finally:
            await engine.close()

    with pytest.raises(BlockedURLError):
        _run(go())
    assert handler.hits == []
