"""Manual takeover (handoff) contract tests.

An operator can pause the agent, take the page over for a login, CAPTCHA or a
sensitive confirmation, then resume. These tests pin the contract:

* the takeover requires the session lease and the owning tenant
* while active, navigation, staging and dispatch are refused, but observation
  stays available and the listing reports the takeover without leaking a lease
* staged actions and approval tickets from before the takeover cannot be
  replayed after it (epoch advances on both transitions)
* a forgotten takeover auto-expires, and a resume is refused while the page is
  outside the session allowlist
* a background goal pauses as ``awaiting_human`` and never closes the session
* the MCP surface and the loopback dashboard expose the same transitions
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from weblens.browser.dashboard import create_dashboard
from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.jobs import GoalJob, GoalRunner, StepSpec
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import (
    BrowserActionRejected,
    BrowserDomainBlocked,
    BrowserError,
    BrowserInvalidLease,
    BrowserSessionClosed,
)
from weblens.mcp_server import build_server
from weblens.service import WebLens
from weblens.tenancy import ApiKeyRegistry

TENANT = "test-tenant"
KEY = "key-handoff-0000"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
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
        browser_session_idle_s=600,
        browser_max_steps=10,
        browser_max_text_chars=500,
        browser_handoff_ttl_s=30.0,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def runtime(settings: Settings, clock: Clock) -> BrowserRuntime:
    return BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)


async def _open(runtime: BrowserRuntime) -> tuple[str, str]:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    return created["session_id"], created["lease"]


# --- pause / resume state machine ----------------------------------------------


async def test_begin_handoff_pauses_the_agent_and_resume_restores_it(runtime: BrowserRuntime) -> None:
    engine = runtime.adapter
    assert isinstance(engine, FakeBrowserEngine)
    sid, lease = await _open(runtime)
    await runtime.navigate(TENANT, sid, lease, "https://example.com/start")
    prepared = await runtime.prepare_action(TENANT, sid, lease, "click", node="Next")
    assert prepared.status == "waiting_approval"
    epoch_before = (await runtime.list_sessions(TENANT))[0]["epoch"]

    started = await runtime.begin_handoff(TENANT, sid, lease, "login")
    assert started["status"] == "handoff_active"
    assert started["visible"] is True
    assert started["reason"] == "login"
    assert started["observation"]["url"] == "https://example.com/start"
    page = runtime._sessions[(TENANT, sid)].page
    assert engine.revealed == [page]

    with pytest.raises(BrowserActionRejected):
        await runtime.navigate(TENANT, sid, lease, "https://example.com/next")
    with pytest.raises(BrowserActionRejected):
        await runtime.prepare_action(TENANT, sid, lease, "click", node="Next")
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(TENANT, sid, lease, prepared.approval_id, prepared.action_hash)
    # The ticket is cleared the moment the human takes over.
    assert await runtime.list_approvals(TENANT) == []

    # Observation stays available so the agent can see what the human did.
    observed = await runtime.observe(TENANT, sid, lease)
    assert observed.url == "https://example.com/start"

    rows = await runtime.list_sessions(TENANT)
    assert rows[0]["handoff"]["reason"] == "login"
    assert rows[0]["handoff"]["handoff_id"] == started["handoff_id"]
    assert "lease" not in rows[0]

    resumed = await runtime.end_handoff(TENANT, sid, lease, started["handoff_id"])
    assert resumed["status"] == "resumed"
    assert resumed["epoch"] == epoch_before + 2  # advanced on begin and on end
    assert await runtime.handoff_state(TENANT, sid, lease) is None

    # Nothing staged before the takeover can be replayed after it.
    with pytest.raises(BrowserError):
        await runtime.execute_action(TENANT, sid, lease, prepared.approval_id, prepared.action_hash)

    after = await runtime.navigate(TENANT, sid, lease, "https://example.com/next")
    assert after.url == "https://example.com/next"


async def test_handoff_requires_the_session_tenant_and_lease(runtime: BrowserRuntime) -> None:
    sid, lease = await _open(runtime)
    with pytest.raises(BrowserInvalidLease):
        await runtime.begin_handoff(TENANT, sid, "wrong-lease")
    with pytest.raises(BrowserSessionClosed):
        await runtime.begin_handoff("other-tenant", sid, lease)
    with pytest.raises(BrowserSessionClosed):
        await runtime.handoff_state("other-tenant", sid, lease)

    started = await runtime.begin_handoff(TENANT, sid, lease, "captcha")
    with pytest.raises(BrowserActionRejected):
        await runtime.begin_handoff(TENANT, sid, lease, "again")
    with pytest.raises(BrowserActionRejected):
        await runtime.end_handoff(TENANT, sid, lease, "bh_wrong_id")
    assert await runtime.handoff_state(TENANT, sid, lease) is not None

    done = await runtime.end_handoff(TENANT, sid, lease, started["handoff_id"])
    assert done["status"] == "resumed"
    with pytest.raises(BrowserActionRejected):
        await runtime.end_handoff(TENANT, sid, lease)


async def test_handoff_expires_so_a_forgotten_takeover_cannot_freeze_a_session(
    settings: Settings, clock: Clock
) -> None:
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)
    sid, lease = await _open(runtime)
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    with pytest.raises(BrowserActionRejected):
        await runtime.navigate(TENANT, sid, lease, "https://example.com/x")

    clock.advance(settings.browser_handoff_ttl_s + 1.0)
    assert await runtime.handoff_state(TENANT, sid, lease) is None
    observed = await runtime.navigate(TENANT, sid, lease, "https://example.com/x")
    assert observed.url == "https://example.com/x"


async def test_resume_is_refused_while_the_page_is_outside_the_allowlist(runtime: BrowserRuntime) -> None:
    sid, lease = await _open(runtime)
    await runtime.navigate(TENANT, sid, lease, "https://example.com/")
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    page = runtime._sessions[(TENANT, sid)].page
    page.url = "https://evil.test/steal"

    with pytest.raises(BrowserDomainBlocked):
        await runtime.end_handoff(TENANT, sid, lease)
    # The takeover stays active so the operator can navigate back and resume.
    assert await runtime.handoff_state(TENANT, sid, lease) is not None

    page.url = "https://example.com/account"
    resumed = await runtime.end_handoff(TENANT, sid, lease)
    assert resumed["status"] == "resumed"
    assert resumed["observation"]["url"] == "https://example.com/account"


async def test_handoff_can_be_disabled(tmp_path) -> None:
    settings = Settings(
        browser_agent_enabled=True,
        browser_handoff_enabled=False,
        cache_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings))
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    with pytest.raises(BrowserActionRejected):
        await runtime.begin_handoff(TENANT, created["session_id"], created["lease"], "login")


class NoRevealEngine(FakeBrowserEngine):
    """Adapter without a window to surface; the takeover must still pause."""

    reveal = None  # type: ignore[assignment]


async def test_handoff_without_reveal_says_no_window_was_shown(settings: Settings, clock: Clock) -> None:
    runtime = BrowserRuntime(settings, adapter=NoRevealEngine(settings), clock=clock)
    sid, lease = await _open(runtime)
    started = await runtime.begin_handoff(TENANT, sid, lease, "captcha")
    assert started["status"] == "handoff_active"
    assert started["visible"] is False
    assert "WEBLENS_BROWSER_VISIBLE" in started["note"]
    with pytest.raises(BrowserActionRejected):
        await runtime.navigate(TENANT, sid, lease, "https://example.com/x")


# --- background goals ----------------------------------------------------------


async def _settle(runner: GoalRunner, job_id: str, tenant: str = TENANT) -> GoalJob:
    for _ in range(200):
        job = runner.get(job_id, tenant)
        if job is not None and job.status in {
            "ok",
            "partial",
            "blocked",
            "failed",
            "cancelled",
            "awaiting_approval",
            "awaiting_human",
        }:
            return job
        await asyncio.sleep(0.01)
    raise AssertionError("job did not settle")


async def test_goal_pauses_as_awaiting_human_during_a_takeover(settings: Settings, clock: Clock) -> None:
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)
    runner = GoalRunner(settings, runtime)
    sid, lease = await _open(runtime)
    await runtime.begin_handoff(TENANT, sid, lease, "login")

    steps = [StepSpec(kind="navigate", url="https://example.com/a")]
    submitted = runner.submit(TENANT, sid, lease, "walk", steps, close_on_finish=True)
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "awaiting_human"
    assert "manual takeover" in (job.error or "")
    assert job.steps == []
    # The session the human is driving must not be closed by the runner.
    assert await runtime.handoff_state(TENANT, sid, lease) is not None

    await runtime.end_handoff(TENANT, sid, lease)
    again = runner.submit(TENANT, sid, lease, "walk", steps, close_on_finish=False)
    final = await _settle(runner, again["job_id"])
    assert final.status == "ok"
    assert final.final_url == "https://example.com/a"


async def test_step_reports_awaiting_human_when_dispatch_is_refused_by_a_takeover(
    settings: Settings, clock: Clock
) -> None:
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)
    runner = GoalRunner(settings, runtime)
    sid, lease = await _open(runtime)
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    job = GoalJob(
        job_id="bj_test",
        tenant=TENANT,
        session_id=sid,
        lease=lease,
        goal="walk",
        total_steps=1,
    )
    outcome = await runner._step(job, 0, StepSpec(kind="navigate", url="https://example.com/a"), False)
    assert outcome["semantic_status"] == "awaiting_human"
    assert outcome["dispatched"] is False
    assert "manual takeover" in outcome["error"]


# --- MCP surface ---------------------------------------------------------------


async def _call(server, name: str, **arguments) -> dict:
    raw = await server.call_tool(name, arguments)
    content = getattr(raw, "content", None)
    if content:
        text = content[0] if isinstance(content[0], str) else getattr(content[0], "text", str(content[0]))
    elif isinstance(raw, tuple):
        text = raw[0]
    else:
        text = raw if isinstance(raw, str) else str(raw)
    if not isinstance(text, str):
        text = getattr(text, "text", str(text))
    return json.loads(text)


async def test_mcp_tools_begin_and_end_a_takeover(tmp_path) -> None:
    settings = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    service = WebLens(settings)
    server = build_server(service, profile="full")
    service._browser_runtime.adapter = FakeBrowserEngine(settings)  # type: ignore[union-attr]

    created = await _call(server, "browser_session_create", allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]

    started = await _call(server, "browser_handoff_begin", session_id=sid, lease=lease, reason="login")
    assert started["status"] == "handoff_active"
    assert started["visible"] is True

    blocked = await _call(server, "browser_navigate", session_id=sid, lease=lease, url="https://example.com/x")
    assert blocked["status"] == "error"
    assert blocked["err"] == "browser_action_rejected"

    ended = await _call(server, "browser_handoff_end", session_id=sid, lease=lease, handoff_id=started["handoff_id"])
    assert ended["status"] == "resumed"
    walked = await _call(server, "browser_navigate", session_id=sid, lease=lease, url="https://example.com/x")
    assert walked["url"] == "https://example.com/x"


# --- dashboard surface ---------------------------------------------------------


def _dash_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        browser_agent_enabled=True,
        browser_dashboard_enabled=True,
        api_keys=json.dumps({TENANT: KEY}),
        allowed_hosts="localhost,127.0.0.1",
        allowed_origins="localhost",
        cache_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    base.update(overrides)
    return Settings(**base)


async def test_purge_idle_and_resolve_keep_a_session_under_active_handoff(tmp_path) -> None:
    clock = Clock()
    settings = Settings(
        browser_agent_enabled=True,
        browser_session_idle_s=60,
        browser_handoff_ttl_s=600,
        cache_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=clock)
    sid, lease = await _open(runtime)
    started = await runtime.begin_handoff(TENANT, sid, lease, "login")
    clock.advance(settings.browser_session_idle_s + 1)
    assert clock.now < started["expires_at"]

    await runtime._purge_idle(TENANT)
    rows = await runtime.list_sessions(TENANT)
    assert [row["session_id"] for row in rows] == [sid]
    assert await runtime.handoff_state(TENANT, sid, lease) is not None

    ended = await runtime.end_handoff(TENANT, sid, lease, started["handoff_id"])
    assert ended["status"] == "resumed"


async def test_dashboard_handoff_routes_require_csrf_and_drive_the_takeover(tmp_path) -> None:
    settings = _dash_settings(tmp_path)
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings))
    app = create_dashboard(settings, ApiKeyRegistry(settings.api_key_map), runtime=runtime)
    sid, lease = await _open(runtime)

    base = {"X-API-Key": KEY, "Host": "localhost"}
    mutating = dict(base)
    mutating.update({"X-WebLens-CSRF": "1", "Origin": "http://localhost"})
    body = {"session_id": sid, "lease": lease, "reason": "login"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        assert (await client.post("/browser/api/handoff/begin", json=body)).status_code == 401
        assert (await client.post("/browser/api/handoff/begin", json=body, headers=base)).status_code == 403
        assert (
            await client.post(
                "/browser/api/handoff/begin",
                json={"session_id": sid},
                headers=mutating,
            )
        ).status_code == 400

        started = await client.post("/browser/api/handoff/begin", json=body, headers=mutating)
        assert started.status_code == 200
        started_body = started.json()
        assert started_body["status"] == "handoff_active"
        assert started_body["visible"] is True
        with pytest.raises(BrowserActionRejected):
            await runtime.navigate(TENANT, sid, lease, "https://example.com/x")

        listed = await client.get("/browser/api/sessions", headers=base)
        assert listed.status_code == 200
        assert listed.json()[0]["handoff"]["reason"] == "login"

        ended = await client.post(
            "/browser/api/handoff/end",
            json={"session_id": sid, "lease": lease, "handoff_id": started_body["handoff_id"]},
            headers=mutating,
        )
        assert ended.status_code == 200
        assert ended.json()["status"] == "resumed"
        assert await runtime.handoff_state(TENANT, sid, lease) is None
