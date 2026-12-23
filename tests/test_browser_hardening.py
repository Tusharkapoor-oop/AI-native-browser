"""Hardening tests for approvals, DOM drift, delayed effects and screenshots.

These extend the contract suite with the dashboard approval queue and the
freshness/verification details added after the adversarial review:

* a DOM that changes without navigating invalidates a prepared action;
* a delayed post-condition is polled for a bounded window before ``unverified``;
* the dashboard can list pending approvals but never the lease or secret;
* a screenshot is refused on any document exposing a secret field.
"""

from __future__ import annotations

import pytest

from weblens.browser.engine import (
    ActionKind,
    FakeBrowserEngine,
    FakePage,
    PageObservation,
    VerificationPredicate,
)
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserActionRejected, BrowserStaleElement

MINE = "mine"
OTHER = "other"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _settings(**overrides) -> Settings:
    base = dict(
        browser_agent_enabled=True,
        browser_max_steps=10,
        browser_action_ttl_s=60,
        browser_verify_timeout_s=0.6,
    )
    base.update(overrides)
    return Settings(**base)


class ShotEngine(FakeBrowserEngine):
    """Fake engine that can render a screenshot."""

    async def screenshot(self, page: FakePage) -> bytes:
        return b"\x89PNG\r\n\x1a\n"


class DelayedEngine(FakeBrowserEngine):
    """Fake engine whose effect appears a few observations after dispatch."""

    def __init__(self, settings: Settings | None = None, *, delay_polls: int = 2) -> None:
        super().__init__(settings)
        self.delay_polls = delay_polls
        self._countdown = 0

    async def act(self, page: FakePage, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        await super().act(page, kind, node=node, value=value)
        self._countdown = self.delay_polls
        page.text = "processing"

    async def observe(self, page: FakePage, *, max_chars: int = 8000) -> PageObservation:
        if self._countdown > 0:
            self._countdown -= 1
            if self._countdown == 0:
                page.text = "Order confirmed"
        return await super().observe(page, max_chars=max_chars)


async def _open(runtime: BrowserRuntime) -> tuple[str, str]:
    created = await runtime.create_session(MINE, allowed_domains=["example.com"])
    return created["session_id"], created["lease"]


# ==================== submit-like key presses =================================


async def test_press_enter_requires_approval_but_tab_does_not() -> None:
    runtime = BrowserRuntime(_settings(), adapter=FakeBrowserEngine())
    sid, lease = await _open(runtime)

    enter = await runtime.prepare_action(MINE, sid, lease, "press", node="e1", value="Enter")
    assert enter.approval_id is not None

    # A blank value defaults to Enter in the engine, so it submits too.
    defaulted = await runtime.prepare_action(MINE, sid, lease, "press", node="e1")
    assert defaulted.approval_id is not None

    tab = await runtime.prepare_action(MINE, sid, lease, "press", node="e1", value="Tab")
    assert tab.approval_id is None


# ==================== DOM drift ===============================================


async def test_dom_change_without_navigation_invalidates_prepared_action() -> None:
    engine = FakeBrowserEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    page = runtime._sessions[(MINE, sid)].page
    prepared = await runtime.prepare_action(MINE, sid, lease, "click", node="Next")
    # Same document id, same generation, same origin - but the DOM was swapped.
    page.dom_hash = "a-different-dom"
    with pytest.raises(BrowserStaleElement):
        await runtime.execute_action(MINE, sid, lease, prepared.approval_id, prepared.action_hash)
    assert engine.dispatched == []
    assert runtime._sessions[(MINE, sid)].pending_approval is None


async def test_dom_hash_is_bound_into_the_action_hash() -> None:
    engine = FakeBrowserEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    page = runtime._sessions[(MINE, sid)].page
    first = await runtime.prepare_action(MINE, sid, lease, "click", node="Next")
    page.dom_hash = "rewritten"
    second = await runtime.prepare_action(MINE, sid, lease, "click", node="Next")
    assert first.action_hash != second.action_hash


# ==================== delayed effects =========================================


async def test_delayed_postcondition_is_observed_within_window() -> None:
    engine = DelayedEngine(_settings(browser_verify_timeout_s=1.0), delay_polls=2)
    runtime = BrowserRuntime(_settings(browser_verify_timeout_s=1.0), adapter=engine)
    sid, lease = await _open(runtime)
    prepared = await runtime.prepare_action(
        MINE, sid, lease, "click", node="Buy", verification=VerificationPredicate(text_contains="confirmed")
    )
    result = await runtime.execute_action(MINE, sid, lease, prepared.approval_id, prepared.action_hash)
    assert result.dispatched is True
    assert result.verified is True
    assert result.semantic_status == "ok"


async def test_effect_that_never_appears_stays_unverified() -> None:
    engine = DelayedEngine(_settings(browser_verify_timeout_s=0.0), delay_polls=99)
    runtime = BrowserRuntime(_settings(browser_verify_timeout_s=0.0), adapter=engine)
    sid, lease = await _open(runtime)
    prepared = await runtime.prepare_action(
        MINE, sid, lease, "click", node="Buy", verification=VerificationPredicate(text_contains="confirmed")
    )
    result = await runtime.execute_action(MINE, sid, lease, prepared.approval_id, prepared.action_hash)
    assert result.dispatched is True
    assert result.verified is False
    assert result.semantic_status == "unverified"


# ==================== approval queue ==========================================


async def test_pending_approval_is_listed_without_the_lease() -> None:
    engine = FakeBrowserEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    prepared = await runtime.prepare_action(MINE, sid, lease, "type", node="#card", value="4111-secret", sensitive=True)
    rows = await runtime.list_approvals(MINE)
    assert len(rows) == 1
    row = rows[0]
    assert row["approval_id"] == prepared.approval_id
    assert row["action_hash"] == prepared.action_hash
    assert row["kind"] == "type"
    assert row["node"] == "#card"
    blob = repr(rows)
    assert lease not in blob
    assert "4111-secret" not in blob


async def test_approval_queue_is_tenant_and_expiry_scoped() -> None:
    engine = FakeBrowserEngine()
    clock = Clock()
    runtime = BrowserRuntime(_settings(), adapter=engine, clock=clock)
    sid, lease = await _open(runtime)
    await runtime.prepare_action(MINE, sid, lease, "click", node="Pay")
    assert await runtime.list_approvals(OTHER) == []
    assert len(await runtime.list_approvals(MINE)) == 1
    clock.advance(61.0)
    assert await runtime.list_approvals(MINE) == []


async def test_approval_queue_omits_non_approval_prepared_actions() -> None:
    engine = FakeBrowserEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    prepared = await runtime.prepare_action(MINE, sid, lease, "type", node="#q", value="widgets")
    assert prepared.requires_approval is False
    assert await runtime.list_approvals(MINE) == []


async def test_session_listing_redacts_secret_query_parameters() -> None:
    engine = FakeBrowserEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    page = runtime._sessions[(MINE, sid)].page
    page.url = "https://example.com/cb?session=tok-123&x=1"
    rows = await runtime.list_sessions(MINE)
    assert "tok-123" not in repr(rows)
    assert "session=REDACTED" in rows[0]["url"]


# ==================== screenshot refusal ======================================


async def test_screenshot_refused_on_page_with_secret_field() -> None:
    engine = ShotEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    page = runtime._sessions[(MINE, sid)].page
    page.elements = [{"ref": "e1", "selector": "#pw", "role": "textbox", "name": "Password", "input_type": "password"}]
    with pytest.raises(BrowserActionRejected):
        await runtime.screenshot(MINE, sid, lease)


async def test_screenshot_refused_while_sensitive_action_is_pending() -> None:
    engine = ShotEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    await runtime.prepare_action(MINE, sid, lease, "type", node="#card", value="4111", sensitive=True)
    with pytest.raises(BrowserActionRejected):
        await runtime.screenshot(MINE, sid, lease)


async def test_screenshot_allowed_on_an_ordinary_page() -> None:
    engine = ShotEngine()
    runtime = BrowserRuntime(_settings(), adapter=engine)
    sid, lease = await _open(runtime)
    page = runtime._sessions[(MINE, sid)].page
    page.elements = [{"ref": "e1", "selector": "#q", "role": "textbox", "name": "Search", "input_type": "text"}]
    assert await runtime.screenshot(MINE, sid, lease) == b"\x89PNG\r\n\x1a\n"
