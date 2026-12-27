"""Tests for declarative extraction, pagination, find/wait and one-call actions.

These cover the agent-ergonomics surface added on top of the governed runtime:

* ``browser/extract.py`` - deterministic CSS schema extraction from HTML
* ``runtime.observe(offset, limit)`` - bounded text pagination
* ``runtime.find`` / ``runtime.wait_for`` - inexpensive discovery helpers
* ``runtime.extract`` - schema extraction with challenge/allowlist checks
* ``runtime.act`` - one-call convenience that still gates consequential actions

FakeBrowserEngine keeps every case deterministic; no browser is launched.
"""

from __future__ import annotations

import pytest

from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.extract import (
    ExtractionSchemaError,
    extract_from_html,
    parse_schema,
    schema_summary,
)
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserActionRejected

TENANT = "test-tenant"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def settings() -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        browser_max_sessions_per_tenant=10,
        browser_session_idle_s=30,
        browser_max_steps=20,
        browser_max_typed_bytes=200,
        browser_max_text_chars=500,
        browser_action_ttl_s=60,
    )


@pytest.fixture
def runtime(settings: Settings) -> BrowserRuntime:
    return BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())


async def _session_obj(runtime: BrowserRuntime, session_id: str):
    async with runtime._lock:
        return runtime._sessions.get((TENANT, session_id))


PRODUCT_HTML = """<!doctype html><html><body>
<div class="product" data-sku="SKU: AB-12">
  <h1>Blue Widget</h1>
  <span class="price">$1,299.50</span>
  <a class="buy" href="/buy/ab-12">Buy</a>
  <span class="tag">sale</span><span class="tag">new</span>
</div>
<div class="product" data-sku="SKU: CD-34">
  <h1>Red Gadget</h1>
  <span class="price">$20</span>
  <a class="buy" href="/buy/cd-34">Buy</a>
  <span class="tag">clearance</span>
</div>
</body></html>"""


# --- pure extraction -----------------------------------------------------------


def test_extract_multiple_records_with_types_and_transforms() -> None:
    schema = {
        "container": "div.product",
        "multiple": True,
        "fields": [
            {"name": "title", "selector": "h1"},
            {"name": "price", "selector": "span.price", "type": "number"},
            {"name": "href", "selector": "a.buy", "attr": "href", "absolute": True},
            {"name": "sku", "attr": "data-sku", "regex": r"SKU:\s*([A-Z0-9-]+)", "group": 1},
            {"name": "tags", "selector": "span.tag", "all": True},
        ],
    }
    result = extract_from_html(PRODUCT_HTML, schema, base_url="https://shop.example/catalog")
    assert result["status"] == "ok"
    assert result["count"] == 2
    first, second = result["records"]
    assert first == {
        "title": "Blue Widget",
        "price": 1299.5,
        "href": "https://shop.example/buy/ab-12",
        "sku": "AB-12",
        "tags": ["sale", "new"],
    }
    assert second["title"] == "Red Gadget"
    assert second["price"] == 20
    assert second["sku"] == "CD-34"
    assert second["tags"] == ["clearance"]


def test_extract_single_record_and_markdown_html() -> None:
    html = "<html><body><article><h2>Hello</h2><p>World</p></article></body></html>"
    schema = {
        "container": "article",
        "fields": [
            {"name": "heading", "selector": "h2", "type": "markdown"},
            {"name": "raw", "selector": "p", "type": "html"},
            {"name": "outer", "selector": "p", "type": "outer_html"},
            {"name": "missing", "selector": ".nope"},
        ],
    }
    result = extract_from_html(html, schema)
    assert result["count"] == 1
    record = result["records"][0]
    assert record["heading"] == "## Hello"
    assert record["raw"] == "World"
    assert "<p>World</p>" in record["outer"]
    assert record["missing"] is None


def test_extract_replace_and_all_limit() -> None:
    schema = {
        "container": "div.product",
        "fields": [
            {"name": "title", "selector": "h1", "replace": {"Widget": "Thing"}},
            {"name": "tags", "selector": "span.tag", "all": True, "limit": 1},
        ],
    }
    result = extract_from_html(PRODUCT_HTML, schema)
    assert result["records"][0]["title"] == "Blue Thing"
    assert result["records"][0]["tags"] == ["sale"]


def test_extract_truncates_multiple_records_with_warning() -> None:
    schema = {
        "container": "div.product",
        "multiple": True,
        "limit": 1,
        "fields": [{"name": "title", "selector": "h1"}],
    }
    result = extract_from_html(PRODUCT_HTML, schema)
    assert result["count"] == 1
    assert result["warnings"] == ["truncated_to_1_records"]


def test_extract_missing_container_is_ok_with_warning() -> None:
    schema = {"container": ".does-not-exist", "fields": [{"name": "title", "selector": "h1"}]}
    result = extract_from_html(PRODUCT_HTML, schema)
    assert result["status"] == "ok"
    assert result["records"] == []
    assert result["count"] == 0
    assert result["warnings"] == ["container_not_found"]


def test_extract_redacts_secret_fields_like_observation() -> None:
    html = (
        "<html><body><form>"
        '<input type="password" name="password" value="hunter2">'
        '<input type="text" name="email" value="a@b.example">'
        "</form></body></html>"
    )
    schema = {
        "container": "form",
        "fields": [
            {"name": "pw", "selector": "input[name=password]", "attr": "value"},
            {"name": "email", "selector": "input[name=email]", "attr": "value"},
        ],
    }
    result = extract_from_html(html, schema)
    record = result["records"][0]
    assert record["pw"] == "REDACTED"
    assert record["email"] == "a@b.example"
    assert "hunter2" not in str(result)


def test_extract_blank_html_returns_empty_record() -> None:
    result = extract_from_html("   ", {"fields": [{"name": "x", "selector": "p"}]})
    assert result["status"] == "ok"
    assert result["records"] == [{"x": None}]


@pytest.mark.parametrize(
    "schema",
    [
        "not-a-dict",
        {"fields": []},
        {"fields": [{"name": ""}]},
        {"fields": [{"name": "a"}, {"name": "a"}]},
        {"fields": [{"name": "a", "selector": "div["}]},
        {"fields": [{"name": "a", "type": "bogus"}]},
        {"fields": [{"name": "a", "limit": 0}]},
        {"fields": [{"name": "a", "regex": "("}]},
        {"fields": [{"name": "a", "replace": 3}]},
        {"fields": [{"name": "a"}], "limit": 0},
        {"fields": [{"name": "a"}], "multiple": "yes"},
        {"fields": [{"name": f"f{i}"} for i in range(41)]},
    ],
)
def test_extract_malformed_schema_fails_closed(schema) -> None:
    with pytest.raises(ExtractionSchemaError):
        parse_schema(schema)


def test_extract_schema_summary_is_compact() -> None:
    summary = schema_summary({"container": "div.p", "fields": [{"name": "title", "selector": "h1"}]})
    assert summary == '{"container":"div.p","multiple":null,"fields":["title"]}'


def test_extract_bad_field_selector_raises() -> None:
    with pytest.raises(ExtractionSchemaError, match="invalid CSS selector"):
        extract_from_html(PRODUCT_HTML, {"fields": [{"name": "x", "selector": "div["}]})


# --- runtime pagination / find / wait / extract / act --------------------------


async def test_observe_paginates_text(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = "https://example.com/"
    session.page.text = "".join(str(i % 10) for i in range(200))

    page = await runtime.observe(TENANT, sid, lease, offset=10, limit=20)
    assert page.text == session.page.text[10:30]
    assert page.text_offset == 10
    assert page.next_offset == 30
    assert page.text_truncated is True

    tail = await runtime.observe(TENANT, sid, lease, offset=180, limit=20)
    assert tail.text == session.page.text[180:200]
    assert tail.next_offset is None
    assert tail.text_truncated is False

    done = await runtime.observe(TENANT, sid, lease, offset=190, limit=20)
    assert done.text == session.page.text[190:200]
    assert done.next_offset is None
    assert done.text_truncated is False

    small = await runtime.observe(TENANT, sid, lease, offset=195)
    assert small.text == session.page.text[195:200]


async def test_observe_rejects_bad_pagination(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserActionRejected):
        await runtime.observe(TENANT, created["session_id"], created["lease"], offset=-1)
    with pytest.raises(BrowserActionRejected):
        await runtime.observe(TENANT, created["session_id"], created["lease"], limit=0)
    with pytest.raises(BrowserActionRejected):
        await runtime.observe(TENANT, created["session_id"], created["lease"], limit=30001)


async def test_find_returns_text_snippets_and_elements(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = "https://example.com/"
    session.page.text = "Intro. " + "alpha beta " * 20 + "target phrase here. " + "omega " * 20
    session.page.elements = [
        {"ref": "e1", "role": "button", "name": "Show Target details"},
        {"ref": "e2", "role": "link", "name": "Other", "href": "https://example.com/other"},
    ]
    found = await runtime.find(TENANT, sid, lease, "target")
    assert found["status"] == "ok"
    assert found["count"] >= 1
    assert "target phrase here" in found["text_matches"][0]["snippet"]
    assert found["elements"][0]["ref"] == "e1"

    limited = await runtime.find(TENANT, sid, lease, "alpha", limit=2)
    assert len(limited["text_matches"]) == 2


async def test_find_rejects_empty_query_and_bad_limit(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    with pytest.raises(BrowserActionRejected):
        await runtime.find(TENANT, sid, lease, "   ")
    with pytest.raises(BrowserActionRejected):
        await runtime.find(TENANT, sid, lease, "x", limit=0)


async def test_wait_for_matches_and_times_out(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = "https://example.com/done"
    session.page.text = "Order confirmed"
    matched = await runtime.wait_for(TENANT, sid, lease, text_contains="confirmed", timeout_s=0.5)
    assert matched["status"] == "ok"
    assert matched["matched"] is True

    timed_out = await runtime.wait_for(TENANT, sid, lease, text_contains="never-there", timeout_s=0.05)
    assert timed_out["status"] == "timeout"
    assert timed_out["matched"] is False


async def test_wait_for_requires_a_predicate(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserActionRejected):
        await runtime.wait_for(TENANT, created["session_id"], created["lease"])


async def test_wait_for_blocked_on_challenge(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "Please complete the hCaptcha to continue"
    blocked = await runtime.wait_for(TENANT, sid, lease, text_contains="anything", timeout_s=0.2)
    assert blocked["status"] == "blocked"
    assert blocked["challenge_vendor"] == "hcaptcha"


async def test_extract_runtime_returns_records(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = "https://shop.example/catalog"
    session.page.html = PRODUCT_HTML
    schema = {"container": "div.product", "fields": [{"name": "title", "selector": "h1"}]}
    result = await runtime.extract(TENANT, sid, lease, schema)
    assert result["status"] == "ok"
    assert result["count"] == 2
    assert result["records"][0] == {"title": "Blue Widget"}
    assert result["url"].startswith("https://shop.example/catalog")


async def test_extract_runtime_rejects_bad_schema_before_page(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserActionRejected, match="invalid extraction schema"):
        await runtime.extract(
            TENANT, created["session_id"], created["lease"], {"fields": [{"name": "x", "selector": "div["}]}
        )


async def test_extract_runtime_blocks_on_challenge(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.challenge = True
    schema = {"fields": [{"name": "x", "selector": "p"}]}
    result = await runtime.extract(TENANT, sid, lease, schema)
    assert result["status"] == "blocked"
    assert result["records"] == []


async def test_act_read_only_executes_and_click_is_gated(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = "https://example.com/"
    session.page.elements = [{"ref": "e1", "role": "button", "name": "Buy now"}]

    scrolled = await runtime.act(TENANT, sid, lease, "scroll", value="400")
    assert scrolled["mode"] == "executed"
    assert scrolled["result"]["dispatched"] is True
    assert runtime.adapter.dispatched[-1] == ("scroll", "", "400")

    gated = await runtime.act(TENANT, sid, lease, "click", node="e1")
    assert gated["status"] == "waiting_approval"
    assert gated["mode"] == "approval_required"
    assert gated["prepared"]["requires_approval"] is True
    assert gated["prepared"]["approval_id"]
    assert len(runtime.adapter.dispatched) == 1
