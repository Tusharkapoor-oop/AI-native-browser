"""Contract tests for the governed browser runtime.

These replace the unusable ``<![CDATA[`` dumps that shipped with the repo and
cover the whole policy surface: tenancy, lease, domain allowlist, every budget,
approval lifecycle, freshness, verification and challenge handling.

The clock is injected, so idle expiry and approval expiry are tested without
sleeping and without monkeypatching ``time.time`` (which recursed infinitely in
the original dump).
"""

from __future__ import annotations

import pytest

from weblens.browser.engine import ActionKind, FakeBrowserEngine, VerificationPredicate
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import (
    BrowserActionExpired,
    BrowserActionRejected,
    BrowserBudgetExceeded,
    BrowserDisabled,
    BrowserDomainBlocked,
    BrowserInvalidLease,
    BrowserSessionClosed,
    BrowserStaleElement,
)

TENANT = "test-tenant"


class Clock:
    """Injectable clock so expiry is deterministic and instant."""

    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def settings() -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        browser_max_sessions_per_tenant=10,
        browser_session_idle_s=30,
        browser_max_steps=10,
        browser_max_typed_bytes=100,
        browser_max_text_chars=500,
        browser_action_ttl_s=60,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def runtime(settings: Settings, clock: Clock) -> BrowserRuntime:
    return BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)


async def _session_obj(runtime: BrowserRuntime, session_id: str):
    async with runtime._lock:
        return runtime._sessions.get((TENANT, session_id))


# --- session lifecycle ---------------------------------------------------------


async def test_create_session_and_list(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    assert created["session_id"].startswith("bs_")
    assert created["lease"]
    assert created["epoch"] == 1
    assert created["headless"] is True

    listed = await runtime.list_sessions(TENANT)
    assert len(listed) == 1
    assert listed[0]["session_id"] == created["session_id"]
    assert listed[0]["epoch"] == created["epoch"]
    # Listing is a read. It must never hand back the lease, or anyone who can
    # list sessions (a dashboard, a log scrape) could also drive them.
    assert "lease" not in listed[0]
    assert listed[0]["has_lease"] is True


async def test_sessions_are_tenant_scoped(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    assert await runtime.list_sessions("other-tenant") == []
    with pytest.raises(BrowserSessionClosed):
        await runtime.observe("other-tenant", created["session_id"], created["lease"])


async def test_session_cap_per_tenant(runtime: BrowserRuntime) -> None:
    for _ in range(10):
        await runtime.create_session(TENANT)
    with pytest.raises(BrowserBudgetExceeded):
        await runtime.create_session(TENANT)


async def test_disabled_runtime_refuses(settings: Settings, clock: Clock) -> None:
    settings.browser_agent_enabled = False
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)
    with pytest.raises(BrowserDisabled):
        await runtime.create_session(TENANT)


async def test_close_session(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    closed = await runtime.close(TENANT, created["session_id"], created["lease"])
    assert closed["status"] == "closed"
    with pytest.raises(BrowserSessionClosed):
        await runtime.observe(TENANT, created["session_id"], created["lease"])


async def test_close_requires_valid_lease(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserInvalidLease):
        await runtime.close(TENANT, created["session_id"], "wrong")


# --- navigation ----------------------------------------------------------------


async def test_navigate_allowed(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    await runtime.navigate(TENANT, created["session_id"], created["lease"], "https://example.com/page")
    observed = await runtime.observe(TENANT, created["session_id"], created["lease"])
    assert observed.url == "https://example.com/page"


async def test_navigate_subdomain_of_allowlist(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    await runtime.navigate(TENANT, created["session_id"], created["lease"], "https://docs.example.com/x")
    observed = await runtime.observe(TENANT, created["session_id"], created["lease"])
    assert observed.url == "https://docs.example.com/x"


async def test_navigate_domain_blocked(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(TENANT, created["session_id"], created["lease"], "https://evil.com")


async def test_navigate_suffix_trick_blocked(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(TENANT, created["session_id"], created["lease"], "https://notexample.com")


async def test_navigate_rejects_non_http(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(TENANT, created["session_id"], created["lease"], "file:///etc/passwd")


async def test_navigate_budget_steps(runtime: BrowserRuntime, settings: Settings) -> None:
    created = await runtime.create_session(TENANT)
    for i in range(settings.browser_max_steps):
        await runtime.navigate(TENANT, created["session_id"], created["lease"], f"https://example.com/{i}")
    with pytest.raises(BrowserBudgetExceeded):
        await runtime.navigate(TENANT, created["session_id"], created["lease"], "https://example.com/extra")


# --- lease + idle --------------------------------------------------------------


async def test_lease_invalid(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserInvalidLease):
        await runtime.navigate(TENANT, created["session_id"], "invalid", "https://example.com")


async def test_session_idle_expiry(runtime: BrowserRuntime, settings: Settings, clock: Clock) -> None:
    created = await runtime.create_session(TENANT)
    clock.advance(settings.browser_session_idle_s + 1)
    with pytest.raises(BrowserSessionClosed):
        await runtime.observe(TENANT, created["session_id"], created["lease"])
    # The expired session is gone, not merely rejected.
    assert await runtime.list_sessions(TENANT) == []


async def test_activity_refreshes_idle_timer(runtime: BrowserRuntime, settings: Settings, clock: Clock) -> None:
    created = await runtime.create_session(TENANT)
    clock.advance(settings.browser_session_idle_s - 1)
    await runtime.observe(TENANT, created["session_id"], created["lease"])
    clock.advance(settings.browser_session_idle_s - 1)
    observed = await runtime.observe(TENANT, created["session_id"], created["lease"])
    assert observed is not None


# --- budgets -------------------------------------------------------------------


async def test_typed_bytes_budget(runtime: BrowserRuntime, settings: Settings) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    total = 0
    chunk = "a" * 10
    while total + len(chunk) <= settings.browser_max_typed_bytes:
        prepared = await runtime.prepare_action(
            TENANT, sid, lease, ActionKind.TYPE, node="input", value=chunk, sensitive=False
        )
        await runtime.execute_action(TENANT, sid, lease, action_hash=prepared.action_hash)
        total += len(chunk)
    with pytest.raises(BrowserBudgetExceeded):
        await runtime.prepare_action(TENANT, sid, lease, ActionKind.TYPE, node="input", value=chunk, sensitive=False)


async def test_typed_bytes_accounted_server_side(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.TYPE, node="input", value="hello")
    await runtime.execute_action(TENANT, sid, lease, action_hash=prepared.action_hash)
    listed = await runtime.list_sessions(TENANT)
    assert listed[0]["typed_bytes"] == 5


async def test_text_budget_truncates_observation(settings: Settings, clock: Clock) -> None:
    settings.browser_max_text_chars = 500
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine, clock=clock)
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "x" * 5000
    observed = await runtime.observe(TENANT, sid, lease)
    assert len(observed.text) == 500


# --- prepare / approve / execute ----------------------------------------------


async def test_prepare_non_sensitive_no_approval(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT, created["session_id"], created["lease"], ActionKind.TYPE, node="input", value="hello"
    )
    assert prepared.status == "prepared"
    assert prepared.action_hash
    assert prepared.approval_id is None
    assert prepared.expiry is None
    assert prepared.requires_approval is False


async def test_prepare_sensitive_requires_approval(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT,
        created["session_id"],
        created["lease"],
        ActionKind.TYPE,
        node="password",
        value="secret",
        sensitive=True,
    )
    assert prepared.status == "waiting_approval"
    assert prepared.action_hash
    assert prepared.approval_id
    assert prepared.expiry is not None
    assert "value" not in prepared.preview
    assert prepared.preview["value_length"] == len("secret")


async def test_prepare_mutating_click_requires_approval(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT, created["session_id"], created["lease"], ActionKind.CLICK, node="Buy now"
    )
    assert prepared.status == "waiting_approval"
    assert prepared.preview["mutating"] is True


async def test_every_click_requires_approval(runtime: BrowserRuntime) -> None:
    """A click is approval-gated even when its label looks harmless.

    The old contract only gated clicks whose name matched a mutating keyword,
    which meant "Next page" or "Read more" - or any label a hostile page
    chose - could be dispatched with no human in the loop. Every click and
    every submit now needs a one-use approval, because the page chooses the
    label and only the page knows what the click will do.
    """
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT, created["session_id"], created["lease"], ActionKind.CLICK, node="Next page"
    )
    assert prepared.status == "waiting_approval"
    assert prepared.requires_approval is True
    assert prepared.approval_id
    assert prepared.preview["mutating"] is True


async def test_every_submit_requires_approval(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT, created["session_id"], created["lease"], ActionKind.SUBMIT, node="form"
    )
    assert prepared.status == "waiting_approval"
    assert prepared.requires_approval is True
    assert prepared.approval_id


async def test_typing_stays_read_only_by_default(runtime: BrowserRuntime) -> None:
    """Typing into an ordinary field is preparation-only, not an effect.

    Typing does not commit anything on its own. It is bounded by the target
    and origin restrictions instead of by an approval, so a form can be
    filled in without a human clicking through every keystroke.
    """
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT, created["session_id"], created["lease"], ActionKind.TYPE, node="search", value="widgets"
    )
    assert prepared.status == "prepared"
    assert prepared.requires_approval is False


async def test_prepare_rejects_navigate_and_close(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserActionRejected):
        await runtime.prepare_action(TENANT, created["session_id"], created["lease"], ActionKind.NAVIGATE)
    with pytest.raises(BrowserActionRejected):
        await runtime.prepare_action(TENANT, created["session_id"], created["lease"], ActionKind.CLOSE)


async def test_prepare_rejects_unknown_action(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserActionRejected):
        await runtime.prepare_action(TENANT, created["session_id"], created["lease"], "teleport")


async def test_execute_non_sensitive_with_action_hash(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.TYPE, node="input", value="hello")
    result = await runtime.execute_action(TENANT, sid, lease, action_hash=prepared.action_hash)
    assert result.dispatched is True
    assert result.verified is False
    assert result.semantic_status == "unverified"


async def test_execute_sensitive_with_approval(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="password", value="secret", sensitive=True
    )
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.dispatched is True
    assert result.verified is False
    assert result.semantic_status == "unverified"


async def test_execute_sensitive_missing_approval_fails(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="password", value="secret", sensitive=True
    )
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(TENANT, sid, lease, action_hash=prepared.action_hash)


async def test_execute_sensitive_wrong_approval_fails(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="password", value="secret", sensitive=True
    )
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(TENANT, sid, lease, approval_id="wrong", action_hash=prepared.action_hash)


async def test_approval_is_single_use(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="password", value="secret", sensitive=True
    )
    await runtime.execute_action(TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash)
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )


async def test_execute_action_hash_mismatch_fails(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    await runtime.prepare_action(TENANT, sid, lease, ActionKind.TYPE, node="input", value="hello")
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(TENANT, sid, lease, action_hash="wrong")


async def test_execute_without_hash_fails(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(TENANT, created["session_id"], created["lease"])


async def test_execute_stale_element_after_navigation(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button")
    await runtime.navigate(TENANT, sid, lease, "https://example.com/other")
    with pytest.raises(BrowserStaleElement):
        await runtime.execute_action(TENANT, sid, lease, action_hash=prepared.action_hash)


async def test_execute_expired_approval(runtime: BrowserRuntime, clock: Clock) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(
        TENANT, sid, lease, ActionKind.TYPE, node="password", value="secret", sensitive=True
    )
    for _ in range(3):
        clock.advance(25)
        await runtime.observe(TENANT, sid, lease)  # keep the session alive past idle
    with pytest.raises(BrowserActionExpired):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )


# --- verification + challenge --------------------------------------------------


async def test_verification_predicate_success(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "Welcome, success!"
    session.page.url = "https://example.com/success"
    predicate = VerificationPredicate(text_contains="success", url_contains="success")
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button", verification=predicate)
    assert prepared.status == "waiting_approval"
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.dispatched is True
    assert result.verified is True
    assert result.semantic_status == "ok"


async def test_verification_predicate_failure(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "Failure"
    session.page.url = "https://example.com/fail"
    predicate = VerificationPredicate(text_contains="success")
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button", verification=predicate)
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.dispatched is True
    assert result.verified is False
    assert result.semantic_status == "unverified"


async def test_verification_selector_present(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.elements = [{"ref": "e1", "selector": "#done", "role": "button", "name": "Done"}]
    predicate = VerificationPredicate(selector_present="#done")
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button", verification=predicate)
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.verified is True


async def test_challenge_detection_blocks(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.challenge = True
    predicate = VerificationPredicate(text_contains="success")
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button", verification=predicate)
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.dispatched is True
    assert result.verified is False
    assert result.semantic_status == "blocked"


async def test_challenge_evidence_names_vendor(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "Please complete the hCaptcha to continue"
    predicate = VerificationPredicate(text_contains="success")
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="button", verification=predicate)
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.semantic_status == "blocked"
    assert "challenge=detected" in result.evidence
    assert "challenge_vendor=hcaptcha" in result.evidence


async def test_sensitive_value_not_exposed(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    prepared = await runtime.prepare_action(
        TENANT,
        created["session_id"],
        created["lease"],
        ActionKind.TYPE,
        node="password",
        value="secret",
        sensitive=True,
    )
    assert "value" not in prepared.preview


# --- approval binding ------------------------------------------------------------


async def test_approval_is_bound_to_the_lease_epoch(runtime: BrowserRuntime) -> None:
    """A rotated session owner invalidates every pending ticket.

    The epoch marks "who owns this session now". An approval issued to the
    previous owner must not survive a rotation, because the person who
    consented is no longer the party whose action it would be.
    """
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="Buy")
    assert prepared.status == "waiting_approval"

    # Simulate an ownership rotation between prepare and execute.
    session.epoch += 1

    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            TENANT,
            sid,
            lease,
            approval_id=prepared.approval_id,
            action_hash=prepared.action_hash,
        )
    assert not runtime.adapter.dispatched


async def test_approval_is_bound_to_the_origin(runtime: BrowserRuntime) -> None:
    """A ticket consented against one origin cannot be spent on another.

    A page that navigates itself to a different origin between prepare and
    execute would otherwise let an approval for ``shop.example.com`` authorise
    a click on ``evil.example.org`` that reused the same node label.
    """
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.url = "https://example.com/checkout"
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="Pay")
    assert prepared.status == "waiting_approval"

    # The page moved to another origin without changing its document id.
    session.page.url = "https://evil.example.org/pay"

    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            TENANT,
            sid,
            lease,
            approval_id=prepared.approval_id,
            action_hash=prepared.action_hash,
        )
    assert not runtime.adapter.dispatched


async def test_approval_is_bound_to_the_verification_predicate(runtime: BrowserRuntime) -> None:
    """The promise the approver saw is the promise that must be kept.

    If "success" can be redefined after the approval, a narrow consent
    becomes a broad one: approve "the URL contains receipt", then swap the
    predicate for a tautology and the click has been waved through for
    something else entirely.
    """
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    predicate = VerificationPredicate(text_contains="confirmed")
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="Buy", verification=predicate)
    assert prepared.status == "waiting_approval"

    # Rewrite the stored predicate behind the approver's back.
    record = session.pending[prepared.action_hash]
    record.verification = VerificationPredicate(text_contains="something-else")

    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            TENANT,
            sid,
            lease,
            approval_id=prepared.approval_id,
            action_hash=prepared.action_hash,
        )
    assert not runtime.adapter.dispatched


async def test_approval_ticket_is_single_use(runtime: BrowserRuntime) -> None:
    """An approval is consumed by the first dispatch and cannot be replayed."""
    created = await runtime.create_session(TENANT)
    sid, lease = created["session_id"], created["lease"]
    session = await _session_obj(runtime, sid)
    session.page.text = "done"
    prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.CLICK, node="Buy")
    first = await runtime.execute_action(
        TENANT,
        sid,
        lease,
        approval_id=prepared.approval_id,
        action_hash=prepared.action_hash,
    )
    assert first.dispatched is True
    with pytest.raises((BrowserActionRejected, BrowserActionExpired)):
        await runtime.execute_action(
            TENANT,
            sid,
            lease,
            approval_id=prepared.approval_id,
            action_hash=prepared.action_hash,
        )
    assert "secret" not in repr(prepared.to_dict())


# --- shutdown ------------------------------------------------------------------


async def test_shutdown_closes_everything(runtime: BrowserRuntime) -> None:
    created = await runtime.create_session(TENANT)
    await runtime.shutdown()
    with pytest.raises(BrowserSessionClosed):
        await runtime.observe(TENANT, created["session_id"], created["lease"])
