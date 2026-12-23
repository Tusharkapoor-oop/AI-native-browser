"""Background goal runner tests.

The point of these is the honesty contract: a job only reports ``ok`` when every
step dispatched *and* its post-condition was observed. A bot wall is ``blocked``,
a missing post-condition is ``partial``, a raising step is ``failed``.
"""

from __future__ import annotations

import asyncio

import pytest

from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.jobs import GoalRunner, StepSpec
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserBudgetExceeded

TENANT = "test-tenant"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def settings() -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_max_steps=10,
        browser_session_idle_s=600,
        browser_max_typed_bytes=1000,
        browser_max_text_chars=500,
    )


@pytest.fixture
def runtime(settings: Settings) -> BrowserRuntime:
    return BrowserRuntime(settings, adapter=FakeBrowserEngine(settings), clock=Clock())


@pytest.fixture
def runner(settings: Settings, runtime: BrowserRuntime) -> GoalRunner:
    return GoalRunner(settings, runtime)


async def _settle(runner: GoalRunner, job_id: str, tenant: str = TENANT):
    for _ in range(100):
        job = runner.get(job_id, tenant)
        if job is not None and job.status in {
            "ok",
            "partial",
            "blocked",
            "failed",
            "cancelled",
            "awaiting_approval",
        }:
            return job
        await asyncio.sleep(0.01)
    raise AssertionError("job did not settle")


async def test_goal_navigates_and_reports_ok(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [
        StepSpec(kind="navigate", url="https://example.com/a"),
        StepSpec(kind="navigate", url="https://example.com/b"),
    ]
    submitted = runner.submit(
        TENANT, created["session_id"], created["lease"], "walk two pages", steps, close_on_finish=False
    )
    assert submitted["status"] == "queued"
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "ok"
    assert len(job.steps) == 2
    assert all(s["dispatched"] for s in job.steps)
    assert job.final_url == "https://example.com/b"


async def test_goal_submit_returns_immediately(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [StepSpec(kind="navigate", url=f"https://example.com/{i}") for i in range(5)]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "five", steps)
    # The job is queued, not awaited.
    assert submitted["status"] == "queued"
    assert submitted["completed_steps"] == 0
    await _settle(runner, submitted["job_id"])


async def test_goal_verification_hit_is_ok(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    session = runtime._sessions[(TENANT, created["session_id"])]
    session.page.text = "Thanks, your order is confirmed"
    steps = [
        StepSpec(kind="navigate", url="https://example.com/thanks", text_contains="confirmed"),
    ]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "confirm", steps, close_on_finish=False)
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "ok"
    assert job.steps[0]["verified"] is True


async def test_goal_verification_miss_is_partial(
    settings: Settings, runtime: BrowserRuntime, runner: GoalRunner
) -> None:
    created = await runtime.create_session(TENANT)
    session = runtime._sessions[(TENANT, created["session_id"])]
    session.page.text = "nothing useful here"
    steps = [
        StepSpec(kind="navigate", url="https://example.com/x", text_contains="confirmed"),
    ]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "confirm", steps, close_on_finish=False)
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "partial"
    assert job.steps[0]["verified"] is False


async def test_goal_challenge_is_blocked(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    session = runtime._sessions[(TENANT, created["session_id"])]
    session.page.challenge = True
    steps = [StepSpec(kind="navigate", url="https://example.com/captcha")]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "blocked", steps, close_on_finish=False)
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "blocked"


async def test_goal_stops_at_first_blocked(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    session = runtime._sessions[(TENANT, created["session_id"])]
    # A challenge belongs to the document, so navigation re-detects it from the
    # page text. Put the wall in the text, not on the flag.
    session.page.text = "Please verify you are human before continuing"
    steps = [
        StepSpec(kind="navigate", url="https://example.com/1"),
        StepSpec(kind="navigate", url="https://example.com/2"),
    ]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "stop", steps, close_on_finish=False)
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "blocked"
    assert len(job.steps) == 1


async def test_goal_domain_blocked_is_failed(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    steps = [StepSpec(kind="navigate", url="https://evil.com/x")]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "escape", steps, close_on_finish=False)
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "failed"
    assert "BrowserDomainBlocked" in (job.error or "")


async def test_goal_closes_session_on_finish(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [StepSpec(kind="navigate", url="https://example.com")]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "done", steps, close_on_finish=True)
    await _settle(runner, submitted["job_id"])
    assert await runtime.list_sessions(TENANT) == []


async def test_goal_cancel(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [StepSpec(kind="navigate", url=f"https://example.com/{i}") for i in range(10)]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "long", steps, close_on_finish=False)
    cancelled = await runner.cancel(submitted["job_id"], TENANT)
    assert cancelled["status"] == "cancelled"


async def test_goal_cancel_unknown(settings: Settings, runner: GoalRunner) -> None:
    result = await runner.cancel("bj_nope", TENANT)
    assert result["status"] == "not_found"


async def test_goal_list_is_tenant_scoped(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [StepSpec(kind="navigate", url="https://example.com")]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "g", steps, close_on_finish=False)
    await _settle(runner, submitted["job_id"])
    assert len(runner.list(TENANT)) == 1
    assert runner.list("other") == []
    assert runner.get(submitted["job_id"], "other") is None


async def test_goal_rejects_empty_steps(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    with pytest.raises(BrowserBudgetExceeded):
        runner.submit(TENANT, created["session_id"], created["lease"], "empty", [])


async def test_goal_rejects_too_many_steps(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [StepSpec(kind="navigate", url="https://example.com") for _ in range(settings.browser_max_steps + 1)]
    with pytest.raises(BrowserBudgetExceeded):
        runner.submit(TENANT, created["session_id"], created["lease"], "big", steps)


async def test_goal_step_action_with_approval_flows(
    settings: Settings, runtime: BrowserRuntime, runner: GoalRunner
) -> None:
    """A goal runner never approves its own mutating step.

    ``allow_mutation=True`` used to mean "the runner may dispatch clicks on
    its own". That made the approval gate advisory for every background job,
    which is exactly the case where nobody is watching. The runner now stops
    with a ticket and waits for a human to approve the action out of band.
    """
    created = await runtime.create_session(TENANT)
    session = runtime._sessions[(TENANT, created["session_id"])]
    session.page.text = "saved"
    steps = [
        StepSpec(kind="click", node="Save", text_contains="saved", description="submit the form"),
    ]
    submitted = runner.submit(
        TENANT, created["session_id"], created["lease"], "save", steps, allow_mutation=True, close_on_finish=False
    )
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "awaiting_approval"
    assert job.steps[0]["dispatched"] is False
    assert job.steps[0]["semantic_status"] == "awaiting_approval"
    ticket = job.steps[0]["awaiting_approval"]
    assert ticket["approval_id"]
    assert ticket["action_hash"]
    assert job.error


async def test_goal_read_only_step_still_runs(
    settings: Settings, runtime: BrowserRuntime, runner: GoalRunner
) -> None:
    """A goal that only reads is unaffected by the approval gate."""
    created = await runtime.create_session(TENANT)
    session = runtime._sessions[(TENANT, created["session_id"])]
    session.page.text = "hello world"
    steps = [StepSpec(kind="type", node="search", value="widgets", description="fill the box")]
    submitted = runner.submit(
        TENANT, created["session_id"], created["lease"], "search", steps, close_on_finish=False
    )
    job = await _settle(runner, submitted["job_id"])
    assert job.status in {"ok", "partial"}
    assert job.steps[0]["dispatched"] is True


async def test_goal_shutdown_cancels_running(settings: Settings, runtime: BrowserRuntime, runner: GoalRunner) -> None:
    created = await runtime.create_session(TENANT)
    steps = [StepSpec(kind="navigate", url=f"https://example.com/{i}") for i in range(8)]
    submitted = runner.submit(TENANT, created["session_id"], created["lease"], "long", steps, close_on_finish=False)
    await runner.shutdown()
    assert runner.get(submitted["job_id"], TENANT) is not None
