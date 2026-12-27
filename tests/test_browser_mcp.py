"""End-to-end tests for the browser MCP surface.

These go through ``build_server`` and ``call_tool`` exactly as a protocol client
does, so they catch registration, schema and serialisation faults that unit
tests on the runtime cannot see.

The adapter is swapped for the deterministic fake after the server is built,
which is the only seam available without launching Chromium.
"""

from __future__ import annotations

import json

import pytest

from weblens.browser.engine import FakeBrowserEngine
from weblens.config import Settings
from weblens.mcp_server import build_server
from weblens.service import WebLens

BROWSER_TOOLS = {
    "browser_session_create",
    "browser_session_list",
    "browser_navigate",
    "browser_observe",
    "browser_action_prepare",
    "browser_action_execute",
    "browser_act",
    "browser_find",
    "browser_wait",
    "browser_extract",
    "browser_html",
    "browser_links",
    "browser_markdown",
    "browser_metadata",
    "browser_tables",
    "browser_forms",
    "browser_tree",
    "browser_structured_data",
    "browser_cookies",
    "browser_screenshot",
    "browser_pdf",
    "browser_evaluate",
    "browser_handoff_begin",
    "browser_handoff_end",
    "browser_goal_run",
    "browser_goal_status",
    "browser_goal_list",
    "browser_goal_cancel",
    "browser_agent_run",
    "browser_session_close",
}


def _names(server) -> set[str]:
    return {t.name for t in server._tool_manager.list_tools()}


@pytest.fixture
def enabled_server(tmp_path):
    settings = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    service = WebLens(settings)
    server = build_server(service, profile="full")
    runtime = service._browser_runtime
    runtime.adapter = FakeBrowserEngine(settings)
    return server, service, runtime


async def _call(server, name: str, **arguments):
    raw = await server.call_tool(name, arguments)
    # call_tool returns a CallToolResult; pull the text block out of it.
    content = getattr(raw, "content", None)
    if content:
        first = content[0]
        text = first if isinstance(first, str) else getattr(first, "text", str(first))
    elif isinstance(raw, tuple):
        text = raw[0]
    else:
        text = raw if isinstance(raw, str) else str(raw)
    if not isinstance(text, str):
        text = getattr(text, "text", str(text))
    return json.loads(text)


async def test_tools_registered_when_enabled(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    assert _names(server) >= BROWSER_TOOLS


def test_tools_absent_when_disabled(tmp_path) -> None:
    settings = Settings(cache_dir=tmp_path / "cache", search_providers="ddg")
    server = build_server(WebLens(settings), profile="full")
    assert not (BROWSER_TOOLS & _names(server))


def test_goal_tools_absent_when_background_jobs_disabled(tmp_path) -> None:
    settings = Settings(
        browser_agent_enabled=True,
        browser_background_jobs=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    server = build_server(WebLens(settings), profile="full")
    names = _names(server)
    assert not (names & {"browser_goal_run", "browser_goal_status", "browser_goal_list", "browser_goal_cancel"})
    # The interactive browser surface stays available.
    assert "browser_session_create" in names
    assert "browser_navigate" in names


def test_core_profile_with_browser_enabled_keeps_read_only_set(tmp_path) -> None:
    """The core profile is exactly four read-only tools, even with the browser on.

    A profile is a promise about the surface a client gets. If enabling the
    browser silently widened the core profile, every existing client would
    see a different schema budget and a new set of capabilities it never
    asked for.
    """
    settings = Settings(
        browser_agent_enabled=True,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    server = build_server(WebLens(settings), profile="core")
    assert _names(server) == {"web_search", "extract_url", "crawl_site", "deep_research"}


def test_browser_tools_absent_when_stateful_tools_are_refused(tmp_path) -> None:
    """No browser tools on a listener that has no per-tenant identity.

    The browser keeps live sessions across calls and hands out a lease that
    identifies the owner. On a public listener with no API key there is no
    tenant to bind a session to, so the browser has to be absent even when
    the browser flag is on and the profile is full.
    """
    settings = Settings(
        browser_agent_enabled=True,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    server = build_server(WebLens(settings), profile="full", allow_stateful=False)
    assert not (BROWSER_TOOLS & _names(server))


def test_browser_tools_present_when_stateful_and_full(tmp_path) -> None:
    settings = Settings(
        browser_agent_enabled=True,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    server = build_server(WebLens(settings), profile="full", allow_stateful=True)
    assert _names(server) >= BROWSER_TOOLS


def test_runtime_is_composed_once_and_shared(tmp_path) -> None:
    """The MCP layer and the dashboard must see the same runtime.

    The browser owns live sessions. If the MCP layer built its own runtime
    and the dashboard built another, a session created through a tool would
    be invisible in the dashboard, and the dashboard's "execute" would fail
    against a runtime that had never heard of that session. One service owns
    one runtime.
    """
    settings = Settings(
        browser_agent_enabled=True,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    service = WebLens(settings)
    first = service.browser_runtime
    second = service.browser_runtime
    assert first is not None
    assert first is second
    assert service.browser_runner is service.browser_runner


def test_runtime_is_not_composed_when_the_browser_is_disabled(tmp_path) -> None:
    settings = Settings(cache_dir=tmp_path / "cache", search_providers="ddg")
    service = WebLens(settings)
    assert service.browser_runtime is None
    assert service.browser_runner is None


async def test_full_flow_create_navigate_observe(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    created = await _call(server, "browser_session_create", allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]
    assert created["headless"] is True

    await _call(server, "browser_navigate", session_id=sid, lease=lease, url="https://example.com/x")
    observed = await _call(server, "browser_observe", session_id=sid, lease=lease)
    assert observed["url"] == "https://example.com/x"

    listed = await _call(server, "browser_session_list")
    assert len(listed["sessions"]) == 1
    assert "lease" not in listed["sessions"][0]

    closed = await _call(server, "browser_session_close", session_id=sid, lease=lease)
    assert closed["status"] == "closed"


async def test_domain_blocked_is_a_structured_error(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    created = await _call(server, "browser_session_create", allowed_domains=["example.com"])
    payload = await _call(
        server,
        "browser_navigate",
        session_id=created["session_id"],
        lease=created["lease"],
        url="https://evil.com",
    )
    # The machine code survives, so a caller can branch on it instead of
    # parsing prose out of "Error executing tool".
    assert payload["status"] == "error"
    assert payload["err"] == "browser_domain_blocked"


async def test_prepare_execute_round_trip(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    created = await _call(server, "browser_session_create")
    sid, lease = created["session_id"], created["lease"]

    prepared = await _call(
        server, "browser_action_prepare", session_id=sid, lease=lease, kind="type", node="input", value="hello"
    )
    assert prepared["status"] == "prepared"

    result = await _call(
        server, "browser_action_execute", session_id=sid, lease=lease, action_hash=prepared["action_hash"]
    )
    assert result["dispatched"] is True
    assert result["semantic_status"] == "unverified"


async def test_sensitive_value_never_returned(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    created = await _call(server, "browser_session_create")
    prepared = await _call(
        server,
        "browser_action_prepare",
        session_id=created["session_id"],
        lease=created["lease"],
        kind="type",
        node="password",
        value="hunter2",
        sensitive=True,
    )
    assert prepared["status"] == "waiting_approval"
    assert "hunter2" not in json.dumps(prepared)


async def test_goal_run_and_poll(enabled_server) -> None:
    import asyncio

    server, _service, runtime = enabled_server
    queued = await _call(
        server,
        "browser_goal_run",
        goal="read two pages",
        steps=[
            {"kind": "navigate", "url": "https://example.com/a"},
            {"kind": "navigate", "url": "https://example.com/b"},
        ],
        close_on_finish=False,
    )
    assert queued["status"] == "queued"

    for _ in range(200):
        status = await _call(server, "browser_goal_status", job_id=queued["job_id"])
        if status["status"] in {"ok", "partial", "blocked", "failed", "cancelled"}:
            break
        await asyncio.sleep(0.01)
    assert status["status"] == "ok"
    assert status["final_url"] == "https://example.com/b"


async def test_goal_status_unknown_job(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    status = await _call(server, "browser_goal_status", job_id="bj_missing")
    assert status["status"] == "not_found"


async def test_goal_cancel_unknown_job(enabled_server) -> None:
    server, _service, _runtime = enabled_server
    result = await _call(server, "browser_goal_cancel", job_id="bj_missing")
    assert result["status"] == "not_found"


async def test_service_close_shuts_browser_down(enabled_server) -> None:
    server, service, _runtime = enabled_server
    created = await _call(server, "browser_session_create")
    await service.close()
    assert service._browser_runtime._closed is True
    _ = created


async def test_observe_pagination_over_mcp(enabled_server) -> None:
    server, _service, runtime = enabled_server
    created = await _call(server, "browser_session_create")
    sid, lease = created["session_id"], created["lease"]
    session = runtime._sessions[("default", sid)]
    session.page.url = "https://example.com/"
    session.page.text = "abcdefghij" * 10

    first = await _call(server, "browser_observe", session_id=sid, lease=lease, offset=0, limit=25)
    assert first["text"] == session.page.text[:25]
    assert first["next_offset"] == 25
    assert first["text_truncated"] is True

    rest = await _call(server, "browser_observe", session_id=sid, lease=lease, offset=25, limit=100)
    assert rest["text"] == session.page.text[25:]
    assert rest["next_offset"] is None


async def test_find_wait_and_extract_tools(enabled_server) -> None:
    server, _service, runtime = enabled_server
    created = await _call(server, "browser_session_create")
    sid, lease = created["session_id"], created["lease"]
    session = runtime._sessions[("default", sid)]
    session.page.url = "https://shop.example/"
    session.page.text = "Welcome to the shop. Blue widget in stock."
    session.page.elements = [{"ref": "e1", "role": "link", "name": "Blue widget detail"}]
    session.page.html = (
        "<html><body><div class='product'><h1>Blue Widget</h1>"
        "<span class='price'>$12.50</span></div></body></html>"
    )

    found = await _call(server, "browser_find", session_id=sid, lease=lease, query="widget")
    assert found["status"] == "ok"
    assert found["elements"][0]["ref"] == "e1"

    waited = await _call(
        server, "browser_wait", session_id=sid, lease=lease, text_contains="in stock", timeout_s=0.5
    )
    assert waited["status"] == "ok"

    extracted = await _call(
        server,
        "browser_extract",
        session_id=sid,
        lease=lease,
        container="div.product",
        fields=[
            {"name": "title", "selector": "h1"},
            {"name": "price", "selector": ".price", "type": "number"},
        ],
    )
    assert extracted["status"] == "ok"
    assert extracted["records"] == [{"title": "Blue Widget", "price": 12.5}]

    bad = await _call(
        server,
        "browser_extract",
        session_id=sid,
        lease=lease,
        fields=[{"name": "x", "selector": "div["}],
    )
    assert bad["status"] == "error"
    assert bad["err"] == "browser_action_rejected"


async def test_act_tool_executes_read_only_and_gates_click(enabled_server) -> None:
    server, _service, runtime = enabled_server
    created = await _call(server, "browser_session_create")
    sid, lease = created["session_id"], created["lease"]
    session = runtime._sessions[("default", sid)]
    session.page.url = "https://example.com/"
    session.page.elements = [{"ref": "e1", "role": "button", "name": "Buy now"}]

    scrolled = await _call(server, "browser_act", session_id=sid, lease=lease, kind="scroll", value="300")
    assert scrolled["mode"] == "executed"
    assert runtime.adapter.dispatched[-1] == ("scroll", "", "300")

    gated = await _call(server, "browser_act", session_id=sid, lease=lease, kind="click", node="e1")
    assert gated["status"] == "waiting_approval"
    assert gated["prepared"]["approval_id"]
    assert len(runtime.adapter.dispatched) == 1
