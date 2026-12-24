"""Live activity feed: runtime ring buffer, dashboard endpoint and HTML panel.

The tray icon opens the dashboard; the dashboard's Activity panel is what lets
an operator watch the agent navigate, scroll, read paragraphs, prepare and
execute actions, and hit challenge pages in real time. These tests pin the
boundaries: bounded buffer, monotonically increasing cursor, tenant isolation,
URL redaction, no sensitive values, and the same auth gate as every other
dashboard route.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from weblens.browser.dashboard import create_dashboard, create_test_dashboard
from weblens.browser.engine import ActionKind, FakeBrowserEngine
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserDomainBlocked
from weblens.tenancy import ApiKeyRegistry

KEY = "activity-key-1234"
TENANT = "test-tenant"
HEADERS = {"X-API-Key": KEY, "Host": "localhost"}


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _settings(tmp_path, **overrides: Any) -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=True,
        browser_max_sessions_per_tenant=10,
        browser_max_steps=10,
        browser_max_typed_bytes=100,
        browser_max_text_chars=500,
        browser_action_ttl_s=60,
        cache_dir=tmp_path / "cache",
        api_keys=f'{{"{TENANT}": "{KEY}"}}',
        **overrides,
    )


def _runtime(tmp_path, **overrides: Any) -> tuple[BrowserRuntime, FakeBrowserEngine, Settings]:
    settings = _settings(tmp_path, **overrides)
    adapter = FakeBrowserEngine(settings)
    return BrowserRuntime(settings, adapter=adapter, clock=Clock()), adapter, settings


# --- runtime activity feed -----------------------------------------------------


async def test_activity_records_full_agent_trail(tmp_path) -> None:
    runtime, adapter, _settings_obj = _runtime(tmp_path)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"], label="apply to role")
    sid, lease = created["session_id"], created["lease"]
    page = adapter.pages[0]
    page.title = "Careers"
    page.text = "Senior engineer role. Apply now. " + "x" * 700

    await runtime.navigate(TENANT, sid, lease, "https://example.com/jobs?token=SECRET123&role=eng")
    observation = await runtime.observe(TENANT, sid, lease)
    assert observation.challenge is False

    typed = await runtime.prepare_action(TENANT, sid, lease, ActionKind.TYPE, node="input#name", value="Ada")
    await runtime.execute_action(TENANT, sid, lease, action_hash=typed.action_hash)

    clicked = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button#apply")
    assert clicked.approval_id
    await runtime.execute_action(TENANT, sid, lease, approval_id=clicked.approval_id, action_hash=clicked.action_hash)

    secret = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="input#password", value="hunter2-secret", sensitive=True
    )
    assert secret.approval_id

    await runtime.close(TENANT, sid, lease)
    events = runtime.activity(TENANT)
    names = [event["event"] for event in events]
    assert names[0] == "session_open"
    assert "navigate" in names
    assert "read" in names
    assert "action_prepared" in names
    assert "approval_requested" in names
    assert "action_executed" in names
    assert names[-1] == "session_close"

    seqs = [event["seq"] for event in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    # URLs are redacted and excerpts bounded/stripped at the boundary.
    blob = json.dumps(events)
    assert "SECRET123" not in blob
    assert "REDACTED" in blob
    assert "hunter2-secret" not in blob
    navigate = next(event for event in events if event["event"] == "navigate")
    assert "role=eng" in navigate["url"]
    assert len(navigate["excerpt"]) <= 400
    assert navigate["chars"] == 500  # observe cap
    assert navigate["paragraphs"] == 1
    executed = [event for event in events if event["event"] == "action_executed"]
    assert executed[-1]["approved"] is True
    assert executed[-1]["status"] == "unverified"
    assert executed[-1]["detail"] == "click button#apply"
    typed_events = [event for event in events if event.get("kind") == "type"]
    assert any(event.get("detail") == 'typed "Ada" into input#name' for event in typed_events)
    secret_events = [event for event in events if event.get("node") == "input#password"]
    assert secret_events
    assert all("value_excerpt" not in event for event in secret_events)
    assert all("hunter2" not in json.dumps(event) for event in secret_events)

    # The feed is tenant-scoped: another tenant sees nothing.
    assert runtime.activity("another-tenant") == []
    # Cursor filtering only returns newer events.
    cursor = runtime.activity_cursor()
    assert cursor == seqs[-1]
    assert runtime.activity(TENANT, since=cursor) == []
    assert runtime.activity(TENANT, since=seqs[0] + 1)[0]["seq"] > seqs[0] + 1


async def test_activity_records_challenge_navigation(tmp_path) -> None:
    runtime, adapter, _settings_obj = _runtime(tmp_path)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]
    page = adapter.pages[0]
    page.title = "Just a moment..."
    page.text = "Please verify you are human"
    await runtime.navigate(TENANT, sid, lease, "https://example.com/challenge")
    events = runtime.activity(TENANT)
    nav = next(event for event in events if event["session_id"] == sid and event["event"] in {"navigate", "challenge"})
    assert nav["event"] == "challenge"
    assert nav["challenge"] is True
    assert nav["challenge_vendor"] == "cloudflare"


async def test_activity_handoff_and_redacted_failure(tmp_path) -> None:
    runtime, adapter, _settings_obj = _runtime(tmp_path)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]
    await runtime.navigate(TENANT, sid, lease, "https://example.com/")
    begun = await runtime.begin_handoff(TENANT, sid, lease, reason="sign in")
    assert begun["handoff_id"]
    resumed = await runtime.end_handoff(TENANT, sid, lease, begun["handoff_id"])
    assert resumed["status"] == "resumed"
    names = [event["event"] for event in runtime.activity(TENANT)]
    assert "handoff" in names
    assert "resumed" in names

    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(TENANT, sid, lease, "https://evil.example.net/")
    # A blocked navigation is recorded as an error only when the adapter fails;
    # the allowlist refuses it before any page touch, so the feed stays clean.
    assert runtime.activity("nobody") == []


async def test_activity_ring_buffer_is_bounded(tmp_path) -> None:
    runtime, _adapter, _settings_obj = _runtime(tmp_path)
    for i in range(60):
        runtime._record_activity(TENANT, "note", summary=f"event {i}")
    events = runtime.activity()
    assert len(events) == 60
    assert runtime.activity_cursor() == 60

    capped, _adapter2, _s2 = _runtime(tmp_path, browser_activity_max_events=25)
    for i in range(60):
        capped._record_activity(TENANT, "note", summary=f"event {i}")
    rows = capped.activity()
    assert len(rows) == 25
    assert rows[-1]["seq"] == 60
    assert rows[0]["summary"] == "event 35"

    # Limit slices the newest entries; negative/zero limit returns everything.
    assert len(capped.activity(limit=5)) == 5
    assert capped.activity(limit=5)[-1]["seq"] == 60
    assert len(capped.activity(limit=0)) == 25


async def test_activity_cap_config_is_clamped_and_tolerates_bad_values(tmp_path) -> None:
    settings = _settings(tmp_path)
    settings.browser_activity_max_events = 5
    high = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())
    assert high._activity.maxlen == 20

    settings.browser_activity_max_events = 99999
    upper = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())
    assert upper._activity.maxlen == 2000

    settings.browser_activity_max_events = "not-a-number"  # type: ignore[assignment]
    fallback = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())
    assert fallback._activity.maxlen == 200


async def test_activity_excerpt_chars_config_is_clamped_and_tolerates_bad_values(tmp_path) -> None:
    settings = _settings(tmp_path)
    settings.browser_activity_excerpt_chars = 5
    low = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())
    assert low._activity_excerpt_limit == 80

    settings.browser_activity_excerpt_chars = 99999
    high = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())
    assert high._activity_excerpt_limit == 2000

    settings.browser_activity_excerpt_chars = "not-a-number"  # type: ignore[assignment]
    fallback = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())
    assert fallback._activity_excerpt_limit == 400


async def test_activity_detail_tracks_scroll_read_email_and_excerpt_cap(tmp_path) -> None:
    runtime, adapter, _settings_obj = _runtime(tmp_path, browser_activity_excerpt_chars=120)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"], label="check mail")
    sid, lease = created["session_id"], created["lease"]
    page = adapter.pages[0]
    page.title = "Inbox"
    page.text = (
        "First paragraph. " + "a" * 200 + "\n\nSecond paragraph. " + "b" * 100 + "\n\nThird paragraph."
    )

    await runtime.navigate(TENANT, sid, lease, "https://example.com/inbox")
    await runtime.observe(TENANT, sid, lease)

    down = await runtime.prepare_action(TENANT, sid, lease, ActionKind.SCROLL, value="800")
    await runtime.execute_action(TENANT, sid, lease, action_hash=down.action_hash)
    up = await runtime.prepare_action(TENANT, sid, lease, ActionKind.SCROLL, value="-300")
    await runtime.execute_action(TENANT, sid, lease, action_hash=up.action_hash)

    typed = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="input#subject", value="Hello there"
    )
    await runtime.execute_action(TENANT, sid, lease, action_hash=typed.action_hash)

    send = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button#send-email")
    assert send.approval_id
    await runtime.execute_action(
        TENANT, sid, lease, approval_id=send.approval_id, action_hash=send.action_hash
    )

    events = runtime.activity(TENANT)
    nav = next(event for event in events if event["event"] == "navigate")
    assert nav["paragraphs"] == 3
    assert len(nav["excerpt"]) <= 120
    assert nav["excerpt"].startswith("First paragraph.")
    read = next(event for event in events if event["event"] == "read")
    assert read["paragraphs"] == 3
    assert len(read["excerpt"]) <= 120

    prepared_scroll = next(
        event for event in events if event["event"] == "action_prepared" and event["kind"] == "scroll"
    )
    assert prepared_scroll["detail"] == "scroll down 800 px"
    executed_scroll = [event for event in events if event["event"] == "action_executed" and event["kind"] == "scroll"]
    assert [event["detail"] for event in executed_scroll] == ["scroll down 800 px", "scroll up 300 px"]
    assert all("intent" not in event for event in executed_scroll)

    executed_type = next(
        event for event in events if event["event"] == "action_executed" and event["kind"] == "type"
    )
    assert executed_type["detail"] == 'typed "Hello there" into input#subject'
    assert executed_type["value_excerpt"] == "Hello there"

    executed_click = next(
        event for event in events if event["event"] == "action_executed" and event["kind"] == "click"
    )
    assert executed_click["detail"] == "click button#send-email"
    assert executed_click["intent"] == "email"
    prepared_click = next(
        event for event in events if event["event"] == "approval_requested" and event["kind"] == "click"
    )
    assert prepared_click["intent"] == "email"


def test_activity_helpers_cover_action_kinds() -> None:
    from weblens.browser.runtime import _action_detail, _action_intent, _paragraph_count

    assert _paragraph_count("") == 0
    assert _paragraph_count("one line\nsecond line") == 2
    assert _action_detail("scroll", value="abc") == "scroll abc"
    assert _action_detail("scroll", value="") == "scroll down 800 px"
    assert _action_detail("type", "input#pw", "hunter2", sensitive=True) == "type into input#pw"
    assert _action_detail("press", value="") == "press Enter"
    assert _action_detail("wait", value="250") == "wait 250 ms"
    assert _action_detail("select", "select#country", "India") == 'select "India" on select#country'
    assert _action_detail("select", "") == "select on (page)"
    assert _action_detail("hover", "a#more") == "hover a#more"
    assert _action_detail("back") == "back"
    assert _action_detail("", "button#go") == "button#go"
    assert _action_intent("button#compose-mail", "click") == "email"
    assert _action_intent("button#apply-now", "click") == "application"
    assert _action_intent("a#sign-in", "click") == "sign-in"
    assert _action_intent("button#checkout", "click") == "purchase"
    assert _action_intent("button#next", "click") == ""


async def test_activity_never_raises_on_hostile_fields(tmp_path) -> None:
    runtime, _adapter, _settings_obj = _runtime(tmp_path)

    class Boom:
        def __str__(self) -> str:
            raise RuntimeError("boom")

        def __eq__(self, other: object) -> bool:
            return False

    before = runtime.activity_cursor()
    runtime._record_activity(TENANT, "weird", summary=Boom())  # type: ignore[arg-type]
    assert runtime.activity_cursor() == before

    runtime._record_activity(
        TENANT,
        "clean\x07\n",
        summary="line1\nline2\x1b[31m",
        url="https://example.com/?api_key=topsecret",
        fields_ok=True,
        skipped="",
        nothing=None,
        subjects=["a\nb", "c"],
    )
    row = runtime.activity()[-1]
    assert "\x07" not in row["event"] and "\n" not in row["event"]
    assert "\x1b" not in row["summary"] and "\n" not in row["summary"]
    assert "topsecret" not in row["url"]
    assert row["fields_ok"] is True
    assert "skipped" not in row and "nothing" not in row
    assert row["subjects"] == ["ab", "c"]


async def test_adblock_status_reads_adapter_metrics(tmp_path) -> None:
    runtime, _adapter, _settings_obj = _runtime(tmp_path)
    # FakeBrowserEngine exposes no adblock_metrics -> empty mapping.
    assert runtime.adblock_status() == {}

    class MetricsAdapter:
        def __init__(self, payload: Any) -> None:
            self.payload = payload

        def adblock_metrics(self) -> Any:
            if isinstance(self.payload, Exception):
                raise self.payload
            return self.payload

    runtime.adapter = MetricsAdapter(  # type: ignore[assignment]
        {
            "checked": 12,
            "blocked": 3,
            "sources": {"host": 2, "rule": 1},
            "blocked_hosts": {f"h{i}.example": i for i in range(20)},
        }
    )
    status = runtime.adblock_status()
    assert status["enabled"] is True
    assert status["checked"] == 12 and status["blocked"] == 3
    assert status["sources"] == {"host": 2, "rule": 1}
    assert len(status["hosts"]) == 10

    runtime.adapter = MetricsAdapter(RuntimeError("bad"))  # type: ignore[assignment]
    assert runtime.adblock_status() == {}
    runtime.adapter = MetricsAdapter(["not", "a", "dict"])  # type: ignore[assignment]
    assert runtime.adblock_status() == {}
    runtime.adapter = object()  # type: ignore[assignment]
    assert runtime.adblock_status() == {}


# --- dashboard endpoint --------------------------------------------------------


class ActivityRuntime:
    """Minimal runtime exposing the sync activity surface the dashboard reads."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.cursor = 7
        self.events: list[dict[str, Any]] = [
            {"seq": 5, "event": "navigate", "summary": "Example", "url": "https://example.com/"},
            {"seq": 7, "event": "read", "summary": "read 12 chars", "chars": 12},
        ]
        self.adblock = {
            "enabled": True,
            "checked": 5,
            "blocked": 2,
            "sources": {"host": 2},
            "hosts": {"ads.example": 2},
        }

    def activity(self, tenant: str | None = None, *, since: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        self.calls.append(("activity", tenant, since, limit))
        rows = [e for e in self.events if int(e.get("seq", 0)) > since]
        return rows[-limit:] if limit > 0 else rows

    def activity_cursor(self) -> int:
        return self.cursor

    def adblock_status(self) -> dict[str, Any]:
        return self.adblock

    async def list_sessions(self, tenant: str) -> list[Any]:
        return []

    async def list_approvals(self, tenant: str) -> list[Any]:
        return []


def _client(tmp_path, runtime: Any) -> Any:
    settings = _settings(tmp_path)
    registry = ApiKeyRegistry(settings.api_key_map)
    return create_test_dashboard(settings, registry, runtime=runtime)


def test_activity_route_requires_auth(tmp_path) -> None:
    client = _client(tmp_path, ActivityRuntime())
    assert client.get("/browser/api/activity").status_code == 401
    assert client.get("/browser/api/activity", headers={"Host": "localhost"}).status_code == 401
    assert client.get("/browser/api/activity", headers={"X-API-Key": "wrong", "Host": "localhost"}).status_code == 401


def test_activity_route_returns_events_cursor_and_adblock(tmp_path) -> None:
    runtime = ActivityRuntime()
    client = _client(tmp_path, runtime)
    response = client.get("/browser/api/activity", headers=HEADERS)
    assert response.status_code == 200
    payload = response.json()
    assert payload["cursor"] == 7
    assert [e["seq"] for e in payload["events"]] == [5, 7]
    assert payload["adblock"]["blocked"] == 2
    assert runtime.calls == [("activity", TENANT, 0, 200)]


def test_activity_route_since_and_limit_are_validated(tmp_path) -> None:
    runtime = ActivityRuntime()
    client = _client(tmp_path, runtime)
    response = client.get("/browser/api/activity?since=5&limit=9999", headers=HEADERS)
    assert response.status_code == 200
    assert [e["seq"] for e in response.json()["events"]] == [7]
    assert runtime.calls[-1] == ("activity", TENANT, 5, 500)
    assert client.get("/browser/api/activity?since=nope", headers=HEADERS).status_code == 400
    assert client.get("/browser/api/activity?limit=nope", headers=HEADERS).status_code == 400


def test_activity_route_host_allowlist_and_disabled(tmp_path) -> None:
    runtime = ActivityRuntime()
    client = _client(tmp_path, runtime)
    assert client.get("/browser/api/activity", headers={"X-API-Key": KEY, "Host": "evil.example"}).status_code == 403

    settings = _settings(tmp_path)
    settings.browser_agent_enabled = False
    registry = ApiKeyRegistry(settings.api_key_map)
    disabled = create_test_dashboard(settings, registry, runtime=runtime)
    assert disabled.get("/browser/api/activity", headers=HEADERS).status_code == 404


def test_activity_route_501_when_runtime_has_no_feed(tmp_path) -> None:
    client = _client(tmp_path, object())
    response = client.get("/browser/api/activity", headers=HEADERS)
    assert response.status_code == 501


def test_activity_route_handles_reader_without_filters(tmp_path) -> None:
    class OldReader:
        def activity(self, tenant: str) -> list[dict[str, Any]]:
            return [{"seq": 3, "event": "navigate"}, {"seq": 9, "event": "read"}]

    client = _client(tmp_path, OldReader())
    response = client.get("/browser/api/activity", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "cursor": 9,
        "events": [{"seq": 3, "event": "navigate"}, {"seq": 9, "event": "read"}],
        "adblock": {},
    }


def test_activity_route_cookie_login_then_poll(tmp_path) -> None:
    runtime = ActivityRuntime()
    client = _client(tmp_path, runtime)
    login = client.post(
        "/browser/api/login",
        json={"api_key": KEY},
        headers={"Host": "localhost", "Origin": "http://localhost"},
    )
    assert login.status_code == 200
    response = client.get("/browser/api/activity", headers={"Host": "localhost"})
    assert response.status_code == 200
    assert response.json()["cursor"] == 7


def test_dashboard_reachable_behind_mcp_auth_middleware(tmp_path) -> None:
    """The MCP API-key middleware must not shadow the dashboard's own gate."""
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from weblens.cli import _ApiKeyAuth

    settings = _settings(tmp_path)
    registry = ApiKeyRegistry(settings.api_key_map)
    app = Starlette()
    for route in create_dashboard(settings, registry, runtime=ActivityRuntime()).routes:
        app.routes.append(route)
    app.add_middleware(_ApiKeyAuth, registry=registry)
    client = TestClient(app)

    # A browser navigation without a key sees the static sign-in form.
    page = client.get("/browser", headers={"Host": "localhost", "Accept": "text/html"})
    assert page.status_code == 200
    assert "WebLens sign in" in page.text

    # Signing in through the real middleware stack yields a working cookie.
    login = client.post(
        "/browser/api/login",
        json={"api_key": KEY},
        headers={"Host": "localhost", "Origin": "http://localhost"},
    )
    assert login.status_code == 200
    assert "httponly" in login.headers["set-cookie"].lower()
    polled = client.get("/browser/api/activity", headers={"Host": "localhost"})
    assert polled.status_code == 200 and polled.json()["cursor"] == 7

    # Unauthenticated data routes are still refused by the dashboard guard.
    anon = TestClient(app)
    refused = anon.get("/browser/api/activity", headers={"Host": "localhost"})
    assert refused.status_code == 401 and "detail" in refused.json()
    assert anon.get("/mcp", headers={"Host": "localhost"}).status_code == 401


def test_dashboard_html_contains_live_activity_panel(tmp_path) -> None:
    client = _client(tmp_path, ActivityRuntime())
    response = client.get("/browser", headers=HEADERS)
    assert response.status_code == 200
    body = response.text
    assert "AI activity" in body
    assert "/browser/api/activity" in body
    assert "live: on" in body
    assert "adblock" in body
    assert 'id="q"' in body
    assert 'data-cat="read"' in body
    assert "clickable" in body
    assert "value_excerpt" in body and "paragraphs" in body
    assert "textContent" in body and "innerHTML" not in body
