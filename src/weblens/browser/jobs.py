"""Background goal runner: do a whole web task without blocking the caller.

A caller submits an ordered list of steps and gets a job id back immediately.
The job executes on its own asyncio task, so the MCP call returns in
milliseconds while the browser works. The operator's other work is untouched:
the browser is headless, the job holds no desktop focus, and each job is scoped
to its own session.

The runner is deliberately **not** an LLM. The calling agent does the planning;
this executes the plan deterministically and reports exactly what happened:

* ``ok``       - every step dispatched and its post-condition observed
* ``partial``  - every step dispatched, at least one post-condition unobserved
* ``blocked``  - a step hit a bot wall or challenge; the job stopped there
* ``awaiting_approval`` - a step changes remote state and needs a human decision
* ``awaiting_human`` - the operator took the page over manually; the job paused
  without closing the session, so the human's work survives and the goal can be
  re-run after ``browser_handoff_end``
* ``failed``   - a step raised; the job stopped there
* ``cancelled``- the caller cancelled or the session died mid-run

Stopping on the first non-``ok`` step is intentional. Continuing past an
unverified step is how an agent ends up submitting a form twice.

The runner never approves its own steps. A step that needs approval stops the
job and reports the ticket; dispatching it is a separate, explicit act.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..errors import BrowserBudgetExceeded, BrowserError
from .engine import ActionKind, VerificationPredicate
from .redaction import redact_values
from .runtime import BrowserRuntime

__all__ = ["GoalJob", "GoalRunner", "StepSpec"]

TERMINAL = frozenset({"ok", "partial", "blocked", "failed", "cancelled", "awaiting_approval", "awaiting_human"})


@dataclass(slots=True)
class StepSpec:
    """One step of a goal script.

    ``kind`` is any :class:`ActionKind` except ``navigate``/``close``; those are
    expressed by the ``url`` field and the job's own teardown so the step budget
    stays authoritative.
    """

    kind: str
    node: str = ""
    value: str = ""
    url: str = ""
    sensitive: bool = False
    text_contains: str | None = None
    url_contains: str | None = None
    selector_present: str | None = None
    description: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StepSpec:
        return cls(
            kind=str(raw.get("kind") or raw.get("action") or "").strip().lower(),
            node=str(raw.get("node") or raw.get("target") or ""),
            value=str(raw.get("value") or raw.get("text") or ""),
            url=str(raw.get("url") or ""),
            sensitive=bool(raw.get("sensitive", False)),
            text_contains=raw.get("text_contains"),
            url_contains=raw.get("url_contains"),
            selector_present=raw.get("selector_present"),
            description=str(raw.get("description") or ""),
        )

    def verification(self) -> VerificationPredicate | None:
        if not (self.text_contains or self.url_contains or self.selector_present):
            return None
        return VerificationPredicate(
            text_contains=self.text_contains,
            url_contains=self.url_contains,
            selector_present=self.selector_present,
        )


@dataclass(slots=True)
class GoalJob:
    job_id: str
    tenant: str
    session_id: str
    lease: str
    goal: str
    total_steps: int
    status: str = "queued"
    started_at: float = 0.0
    finished_at: float = 0.0
    steps: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    final_url: str = ""
    final_title: str = ""
    task: asyncio.Task | None = None
    # Prompt-injection signals seen on any step's page. A job that read a page
    # trying to hijack the agent must say so on the job itself, not only on the
    # step that happened to observe it - otherwise a caller reading only the job
    # summary is told "ok" about a page that fought back.
    injection: list[str] = field(default_factory=list)
    # Literal step values, kept only in memory so error text can be scrubbed
    # before it reaches the job summary or the task journal.
    _redact_values: list[str] = field(default_factory=list, repr=False)

    def to_dict(self, *, include_steps: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "goal": self.goal,
            "session_id": self.session_id,
            "total_steps": self.total_steps,
            "completed_steps": sum(1 for s in self.steps if s.get("dispatched")),
            "started_at": self.started_at or None,
            "finished_at": self.finished_at or None,
            "elapsed_s": round((self.finished_at or time.time()) - self.started_at, 3) if self.started_at else 0.0,
            "final_url": self.final_url,
            "final_title": self.final_title,
            "error": self.error or None,
            "injection": list(dict.fromkeys(self.injection)),
        }
        if include_steps:
            out["steps"] = list(self.steps)
        return out


class GoalRunner:
    """Owns background job tasks. One instance per runtime."""

    def __init__(self, settings: Settings, runtime: BrowserRuntime, *, max_jobs: int = 32):
        self.s = settings
        self.runtime = runtime
        self._jobs: dict[str, GoalJob] = {}
        self._max_jobs = max_jobs

    # -- lifecycle ---------------------------------------------------------

    def _prune(self) -> None:
        if len(self._jobs) <= self._max_jobs:
            return
        done = sorted(
            (j for j in self._jobs.values() if j.status in TERMINAL),
            key=lambda j: j.finished_at or j.started_at,
        )
        for job in done[: max(0, len(self._jobs) - self._max_jobs)]:
            self._jobs.pop(job.job_id, None)

    def submit(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        goal: str,
        steps: list[StepSpec],
        *,
        allow_mutation: bool = False,
        close_on_finish: bool = True,
    ) -> dict[str, Any]:
        """Queue a goal and return immediately with the job id."""
        if not steps:
            raise BrowserBudgetExceeded("a goal needs at least one step", code=None)
        limit = max(1, int(getattr(self.s, "browser_max_steps", 40)))
        if len(steps) > limit:
            raise BrowserBudgetExceeded(
                f"goal has {len(steps)} steps but the session budget is {limit}",
                code=None,
            )
        job = GoalJob(
            job_id="bj_" + secrets.token_hex(10),
            tenant=tenant,
            session_id=session_id,
            lease=lease,
            goal=goal,
            total_steps=len(steps),
            _redact_values=[step.value for step in steps if step.value],
        )
        self._jobs[job.job_id] = job
        self._prune()
        journal = getattr(self.runtime, "journal", None)
        if journal is not None:
            try:
                journal.job_start(
                    job.job_id,
                    tenant=tenant,
                    session_id=session_id,
                    total_steps=len(steps),
                )
            except Exception:
                pass
        job.task = asyncio.create_task(
            self._run(job, steps, allow_mutation=allow_mutation, close_on_finish=close_on_finish),
            name=f"weblens-goal-{job.job_id}",
        )
        return job.to_dict(include_steps=False)

    async def _run(
        self,
        job: GoalJob,
        steps: list[StepSpec],
        *,
        allow_mutation: bool,
        close_on_finish: bool,
    ) -> None:
        job.status = "running"
        job.started_at = time.time()
        self._journal_update(job)
        try:
            for index, step in enumerate(steps):
                if job.status == "cancelled":
                    return
                if await self.runtime.handoff_state(job.tenant, job.session_id, job.lease) is not None:
                    # A human is driving the page. Stop before dispatching
                    # anything and leave the session open: closing it would
                    # throw away the login or confirmation they just did.
                    job.status = "awaiting_human"
                    job.error = (
                        "manual takeover is in progress; finish the interaction, call "
                        "browser_handoff_end, then re-run the goal"
                    )
                    return
                outcome = await self._step(job, index, step, allow_mutation)
                job.steps.append(outcome)
                self._journal_update(job)
                if outcome["semantic_status"] == "blocked":
                    job.status = "blocked"
                    job.error = "a bot wall or challenge was detected; stopping"
                    return
                if outcome["semantic_status"] == "awaiting_human":
                    job.status = "awaiting_human"
                    job.error = outcome.get("error") or "manual takeover is in progress"
                    return
                if outcome["semantic_status"] == "awaiting_approval":
                    # The plan needs a human decision. Stop here: continuing
                    # past an unapproved effect is exactly the double-submit
                    # this runner exists to prevent.
                    job.status = "awaiting_approval"
                    job.error = outcome.get("error") or "a step needs explicit approval"
                    return
                if not outcome["dispatched"]:
                    job.status = "failed"
                    job.error = outcome.get("error") or "step did not dispatch"
                    return
                if step.verification() is not None and not outcome["verified"]:
                    # A verification step that misses is a real failure. Keep
                    # going only if the caller marked it non-critical.
                    if not step.description.startswith("optional:"):
                        job.status = "partial"
                        job.error = f"step {index + 1} post-condition not observed"
                        return
            job.status = "ok" if all(s["verified"] or not s["has_predicate"] for s in job.steps) else "partial"
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except BrowserError as exc:
            job.status = "failed"
            job.error = redact_values(f"{type(exc).__name__}: {exc}", job._redact_values)
        except Exception as exc:  # pragma: no cover - defensive
            job.status = "failed"
            job.error = redact_values(f"{type(exc).__name__}: {exc}", job._redact_values)
        finally:
            job.finished_at = time.time()
            await self._finalize(job, close_on_finish)
            self._journal_update(job)

    def _journal_update(self, job: GoalJob) -> None:
        """Best-effort metadata update; the journal is an aid, not a gate for
        job execution. Dispatch still fails closed if the journal is required
        and unavailable (see ``BrowserRuntime.execute_action``)."""
        journal = getattr(self.runtime, "journal", None)
        if journal is None:
            return
        try:
            journal.job_update(
                job.job_id,
                status=job.status,
                completed_steps=sum(1 for step in job.steps if step.get("dispatched")),
                error=redact_values(job.error, job._redact_values),
            )
        except Exception:
            pass

    async def _step(
        self,
        job: GoalJob,
        index: int,
        step: StepSpec,
        allow_mutation: bool,
    ) -> dict[str, Any]:
        base: dict[str, Any] = {
            "index": index,
            "kind": "navigate" if step.url else (step.kind or "navigate"),
            "node": step.node,
            "description": step.description,
            "has_predicate": step.verification() is not None,
            "dispatched": False,
            "verified": False,
            "semantic_status": "failed",
        }
        try:
            if step.url:
                await self.runtime.navigate(job.tenant, job.session_id, job.lease, step.url)
                observation = await self.runtime.observe(job.tenant, job.session_id, job.lease)
                predicate = step.verification()
                verified = False
                if predicate is not None:
                    verified, _ = BrowserRuntime._verify(predicate, observation)
                base.update(
                    dispatched=True,
                    verified=verified,
                    semantic_status=("blocked" if observation.challenge else ("ok" if verified else "unverified")),
                    url=observation.url,
                    title=observation.title,
                    injection=list(observation.injection),
                )
                job.injection.extend(observation.injection)
                return base

            prepared = await self.runtime.prepare_action(
                job.tenant,
                job.session_id,
                job.lease,
                ActionKind(step.kind),
                node=step.node,
                value=step.value,
                sensitive=step.sensitive,
                verification=step.verification(),
                allow_mutation=allow_mutation,
            )
            if prepared.requires_approval:
                # The runner is not an authority. A step that needs approval
                # stops here and reports what it would have done; it never
                # mints its own approval by passing back the id that
                # ``prepare_action`` just issued. That id is the *ticket* for a
                # human decision, and a ticket the requester shows itself is
                # not a permission.
                base.update(
                    dispatched=False,
                    verified=False,
                    semantic_status="awaiting_approval",
                    awaiting_approval={
                        "action_hash": prepared.action_hash,
                        "approval_id": prepared.approval_id,
                        "kind": prepared.kind,
                        "node": prepared.node,
                        "expiry": prepared.expiry,
                    },
                    error=(
                        "this step changes remote state and needs an explicit approval; "
                        "approve it with browser_action_execute, then re-run the goal"
                    ),
                )
                return base
            result = await self.runtime.execute_action(
                job.tenant,
                job.session_id,
                job.lease,
                approval_id=prepared.approval_id,
                action_hash=prepared.action_hash,
            )
            base.update(
                dispatched=result.dispatched,
                verified=result.verified,
                semantic_status=result.semantic_status,
                url=result.url,
                title=result.title,
                warnings=list(result.warnings),
                injection=list(getattr(result, "injection", []) or []),
            )
            job.injection.extend(getattr(result, "injection", []) or [])
            return base
        except BrowserError as exc:
            try:
                handoff = await self.runtime.handoff_state(job.tenant, job.session_id, job.lease)
            except Exception:
                handoff = None
            if handoff is not None:
                base.update(
                    error=(
                        "manual takeover is in progress; finish the interaction, call "
                        "browser_handoff_end, then re-run the goal"
                    ),
                    dispatched=False,
                    semantic_status="awaiting_human",
                )
                return base
            base.update(
                error=redact_values(f"{type(exc).__name__}: {exc}", [step.value]),
                dispatched=False,
                semantic_status="failed",
            )
            return base

    async def _finalize(self, job: GoalJob, close_on_finish: bool) -> None:
        try:
            observation = await self.runtime.observe(job.tenant, job.session_id, job.lease)
            job.final_url = observation.url
            job.final_title = observation.title
            job.injection.extend(observation.injection)
        except Exception:
            pass
        if close_on_finish:
            # Never close a session whose returned approval ticket or manual
            # takeover is still waiting on a human: closing deletes it and
            # invalidates the ticket or discards the takeover's state.
            if job.status in {"awaiting_approval", "awaiting_human"}:
                return
            try:
                # Never close a session a human is currently driving: that
                # would discard the state their manual takeover is building.
                if await self.runtime.handoff_state(job.tenant, job.session_id, job.lease) is not None:
                    return
                await self.runtime.close(job.tenant, job.session_id, job.lease)
            except Exception:
                pass

    # -- inspection --------------------------------------------------------

    def get(self, job_id: str, tenant: str) -> GoalJob | None:
        job = self._jobs.get(job_id)
        if job is None or job.tenant != tenant:
            return None
        return job

    def list(self, tenant: str) -> list[dict[str, Any]]:
        jobs = [j for j in self._jobs.values() if j.tenant == tenant]
        jobs.sort(key=lambda j: j.started_at or 0.0, reverse=True)
        return [j.to_dict(include_steps=False) for j in jobs]

    async def cancel(self, job_id: str, tenant: str) -> dict[str, Any]:
        job = self.get(job_id, tenant)
        if job is None:
            return {"status": "not_found", "job_id": job_id}
        if job.status in TERMINAL:
            return job.to_dict(include_steps=False)
        job.status = "cancelled"
        job.finished_at = time.time()
        if job.task is not None and not job.task.done():
            job.task.cancel()
            try:
                await job.task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.runtime.close(job.tenant, job.session_id, job.lease)
        except Exception:
            pass
        self._journal_update(job)
        return job.to_dict(include_steps=False)

    async def shutdown(self) -> None:
        for job in list(self._jobs.values()):
            if job.status not in TERMINAL and job.task is not None and not job.task.done():
                job.task.cancel()
        await asyncio.sleep(0)
