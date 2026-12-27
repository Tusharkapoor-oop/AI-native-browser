"""Provider-neutral, bounded decision loop.

A provider proposes the next step; ``BrowserRuntime`` remains the only
component that can act, and every rule there still applies. The loop is a thin
orchestrator around the same primitives an agent calls directly:

* the provider returns a :class:`Decision` (or ``None``/``done`` to finish);
* a decision that needs approval stops the loop with ``awaiting_approval`` and
  a ticket - the loop never approves its own proposal;
* a blocked challenge, a failed dispatch or a missed post-condition stops the
  loop instead of guessing past it;
* if the recovery journal reports an uncertain effect or interrupted job for
  the tenant, the loop refuses to start (``needs_review``) until the caller has
  read ``BrowserRuntime.recovery_report(tenant)`` and passed
  ``review_acknowledged=True``. There is no automatic replay of an uncertain
  effect.

The provider interface is deliberately tiny so it can wrap an HTTP LLM, a
local model or a deterministic script. Provider credentials belong to the
provider, never to the browser environment, observations, evidence or logs.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..errors import BrowserError, ProviderReplyError
from .engine import ActionKind, VerificationPredicate
from .runtime import BrowserRuntime

__all__ = [
    "CallableProvider",
    "Decision",
    "DecisionContext",
    "DecisionProvider",
    "ScriptedProvider",
    "run_decision_loop",
]

_STATUS_OK = "ok"
_STATUS_PARTIAL = "partial"
_STATUS_BLOCKED = "blocked"
_STATUS_AWAITING_APPROVAL = "awaiting_approval"
_STATUS_AWAITING_HUMAN = "awaiting_human"
_STATUS_FAILED = "failed"
_STATUS_UNCERTAIN = "uncertain"
_STATUS_NEEDS_REVIEW = "needs_review"
_STATUS_BUDGET = "budget_exhausted"
_STATUS_STALLED = "stalled"
# Small local models can repeat the same step forever. Three identical
# dispatches are allowed (e.g. several scrolls); the fourth identical proposal
# is refused instead of silently burning the remaining decision budget.
_MAX_IDENTICAL_DECISIONS = 4


@dataclass(slots=True)
class Decision:
    """One proposed step. It is data, not authority: the runtime validates it
    and applies approval, budget and staleness rules identically to a direct
    tool call."""

    kind: str = ""
    node: str = ""
    value: str = ""
    url: str = ""
    sensitive: bool = False
    allow_mutation: bool = False
    text_contains: str | None = None
    url_contains: str | None = None
    selector_present: str | None = None
    description: str = ""
    done: bool = False
    answer: str = ""

    @classmethod
    def from_obj(cls, raw: Decision | dict[str, Any] | None) -> Decision | None:
        if raw is None:
            return None
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise TypeError("a decision must be a Decision, a dict, or None")

        def predicate_value(key: str) -> str | None:
            value = raw.get(key)
            if value is None or value == "":
                return None
            if not isinstance(value, str):
                raise TypeError(f"{key} must be a string or None")
            return value

        return cls(
            kind=str(raw.get("kind") or raw.get("action") or "").strip().lower(),
            node=str(raw.get("node") or raw.get("target") or ""),
            value=str(raw.get("value") or raw.get("text") or ""),
            url=str(raw.get("url") or ""),
            sensitive=bool(raw.get("sensitive", False)),
            allow_mutation=bool(raw.get("allow_mutation", False)),
            text_contains=predicate_value("text_contains"),
            url_contains=predicate_value("url_contains"),
            selector_present=predicate_value("selector_present"),
            description=str(raw.get("description") or ""),
            done=bool(raw.get("done", False)),
            answer=str(raw.get("answer") or ""),
        )

    def verification(self) -> VerificationPredicate | None:
        if not (self.text_contains or self.url_contains or self.selector_present):
            return None
        for key in ("text_contains", "url_contains", "selector_present"):
            value = getattr(self, key)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{key} must be a string or None")
        return VerificationPredicate(
            text_contains=self.text_contains,
            url_contains=self.url_contains,
            selector_present=self.selector_present,
        )


@dataclass(slots=True)
class DecisionContext:
    """What the provider sees on each turn.

    ``observation`` is already redacted and injection-labelled by the runtime.
    ``history`` contains only per-step outcomes, never leases or sensitive
    typed values. ``last_result`` repeats the most recent outcome for
    convenience.
    """

    goal: str
    step: int
    observation: Any = None
    history: list[dict[str, Any]] = field(default_factory=list)
    last_result: dict[str, Any] | None = None


@runtime_checkable
class DecisionProvider(Protocol):
    """Propose the next decision, or ``None`` when the goal is complete."""

    async def decide(self, context: DecisionContext) -> Decision | None: ...


class ScriptedProvider:
    """Deterministic provider for tests and local benchmarks."""

    def __init__(self, decisions: list[Decision | dict[str, Any]]):
        self._decisions = list(decisions)
        self._index = 0
        self.calls = 0

    async def decide(self, context: DecisionContext) -> Decision | None:
        self.calls += 1
        if self._index >= len(self._decisions):
            return None
        raw = self._decisions[self._index]
        self._index += 1
        return Decision.from_obj(raw)


class CallableProvider:
    """Adapt any sync or async callable to the provider protocol.

    The callable receives a :class:`DecisionContext` and returns a
    :class:`Decision`, a dict or ``None``. It must not execute browser tools
    itself; returning data is the whole contract.
    """

    def __init__(
        self,
        fn: Callable[[DecisionContext], Decision | dict[str, Any] | None],
    ):
        self._fn = fn
        self.calls = 0

    async def decide(self, context: DecisionContext) -> Decision | None:
        self.calls += 1
        result = self._fn(context)
        if inspect.isawaitable(result):
            result = await result
        return Decision.from_obj(result)


def _provider_failure(exc: BaseException) -> str:
    """Describe a provider failure without echoing untrusted exception text.

    ``ProviderReplyError`` messages are fixed strings built by this package
    (for example ``provider returned HTTP 401`` or ``provider response was
    not valid JSON``) and never carry model output or credentials, so keeping
    the reason tells the caller why the model was not driven. Any other
    exception keeps only its type name: a custom provider's message may embed
    page text or secrets.
    """
    name = type(exc).__name__
    if isinstance(exc, ProviderReplyError):
        detail = " ".join(str(exc).split())[:200]
        if detail:
            return f"provider failed: {name}: {detail}"
    return f"provider failed: {name}"


def _has_predicate_miss(outcome: dict[str, Any]) -> bool:
    return bool(outcome.get("has_predicate")) and not bool(outcome.get("verified"))


def _optional(decision: Decision) -> bool:
    return decision.description.startswith("optional:")


def _decision_signature(decision: Decision) -> tuple[str, str, str, str]:
    return (
        decision.kind or ("navigate" if decision.url else ""),
        decision.node,
        decision.url,
        decision.value,
    )


def _base_outcome(index: int, decision: Decision) -> dict[str, Any]:
    return {
        "index": index,
        "kind": decision.kind or ("navigate" if decision.url else ""),
        "node": decision.node,
        "description": decision.description,
        "has_predicate": decision.verification() is not None,
        "dispatched": False,
        "verified": False,
        "semantic_status": "failed",
    }


def _summary(
    goal: str,
    status: str,
    history: list[dict[str, Any]],
    *,
    started: float,
    error: str = "",
    ticket: dict[str, Any] | None = None,
    recovery: dict[str, Any] | None = None,
    final_observation: Any = None,
    answer: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": status,
        "goal": goal,
        "decisions": len(history),
        "steps": list(history),
        "dispatched": any(bool(step.get("dispatched")) for step in history),
        "verified": any(bool(step.get("verified")) for step in history),
        "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
        "error": error or None,
        "answer": answer,
        "final_url": getattr(final_observation, "url", "") if final_observation is not None else "",
        "final_title": (getattr(final_observation, "title", "") if final_observation is not None else ""),
    }
    if ticket is not None:
        out["awaiting_approval"] = ticket
    if recovery is not None:
        out["recovery"] = recovery
    return out


async def run_decision_loop(
    runtime: BrowserRuntime,
    tenant: str,
    session_id: str,
    lease: str,
    goal: str,
    provider: DecisionProvider,
    *,
    max_decisions: int | None = None,
    close_on_finish: bool = False,
    review_acknowledged: bool = False,
) -> dict[str, Any]:
    """Let ``provider`` propose bounded steps until done, refused or capped."""
    started = time.monotonic()
    history: list[dict[str, Any]] = []
    observation: Any = None
    # ``close_on_finish`` closes only a normally finished session. Paused paths
    # (awaiting_approval, awaiting_human, uncertain) return a live ticket or a
    # human-held session and must leave it open.
    close_session = True

    # --- recovery gate ----------------------------------------------------
    recovery = runtime.recovery_report(tenant)
    counts = recovery.get("counts") or {}
    pending_uncertain = int(counts.get("uncertain_effects", 0)) + int(counts.get("interrupted_jobs", 0))
    if pending_uncertain > 0 and not review_acknowledged:
        return _summary(
            goal,
            _STATUS_NEEDS_REVIEW,
            history,
            started=started,
            error=(
                "the task journal has uncertain effects or interrupted jobs for this tenant; "
                "review them and call again with review_acknowledged=True"
            ),
            recovery=recovery,
        )

    limit = int(max_decisions if max_decisions is not None else getattr(runtime.s, "browser_max_steps", 40))
    limit = max(1, limit)

    try:
        observation = await runtime.observe(tenant, session_id, lease)
    except Exception as exc:
        return _summary(
            goal,
            _STATUS_FAILED,
            history,
            started=started,
            error=f"{type(exc).__name__}: {exc}",
        )

    # A session resumed after an operator approved and executed a step (or
    # after an earlier bounded run paused) carries the last dispatched action.
    # Seed the first turn with it as ``last_result`` so a weak local model sees
    # what already happened instead of repeating the step; it is context only
    # and does not count as a decision.
    prior_result: dict[str, Any] | None = None
    try:
        prior_result = await runtime.last_action(tenant, session_id, lease)
    except Exception:
        prior_result = None

    previous_signature: tuple[str, str, str, str] | None = None
    repeated = 0

    try:
        for index in range(limit):
            try:
                handoff = await runtime.handoff_state(tenant, session_id, lease)
            except BrowserError as exc:
                return _summary(
                    goal,
                    _STATUS_FAILED,
                    history,
                    started=started,
                    error=f"{type(exc).__name__}: {exc}",
                    final_observation=observation,
                )
            if handoff is not None:
                close_session = False
                return _summary(
                    goal,
                    _STATUS_AWAITING_HUMAN,
                    history,
                    started=started,
                    error="manual takeover is in progress; wait for the operator to resume",
                    final_observation=observation,
                )

            context = DecisionContext(
                goal=goal,
                step=index,
                observation=observation,
                history=list(history),
                last_result=history[-1] if history else prior_result,
            )
            try:
                raw = await provider.decide(context)
                decision = Decision.from_obj(raw)
            except Exception as exc:
                return _summary(
                    goal,
                    _STATUS_FAILED,
                    history,
                    started=started,
                    error=_provider_failure(exc),
                    final_observation=observation,
                )

            if decision is None or decision.done:
                status = _STATUS_PARTIAL if any(_has_predicate_miss(step) for step in history) else _STATUS_OK
                # The answer may be carried by the Decision itself (scripted or
                # callable providers) or captured by the HTTP provider's
                # ``last_answer`` (parse_decision_json returns None for done).
                answer = (decision.answer if decision is not None else "") or str(
                    getattr(provider, "last_answer", "") or ""
                )
                return _summary(
                    goal,
                    status,
                    history,
                    started=started,
                    final_observation=observation,
                    answer=answer,
                )

            try:
                decision.verification()
            except Exception as exc:
                return _summary(
                    goal,
                    _STATUS_FAILED,
                    history,
                    started=started,
                    error=_provider_failure(exc),
                    final_observation=observation,
                )

            signature = _decision_signature(decision)
            if signature == previous_signature:
                repeated += 1
            else:
                previous_signature = signature
                repeated = 1
            if repeated >= _MAX_IDENTICAL_DECISIONS:
                outcome = _base_outcome(index, decision)
                outcome.update(
                    dispatched=False,
                    verified=False,
                    semantic_status=_STATUS_STALLED,
                    error=(f"provider repeated the same step {repeated} times; stopped to avoid an action loop"),
                )
                history.append(outcome)
                return _summary(
                    goal,
                    _STATUS_STALLED,
                    history,
                    started=started,
                    error=outcome["error"],
                    final_observation=observation,
                )

            outcome = _base_outcome(index, decision)
            if decision.url:
                # Record what was actually dispatched: a decision carrying a URL
                # navigates even if it also named a kind.
                outcome["kind"] = "navigate"
                try:
                    obs = await runtime.navigate(tenant, session_id, lease, decision.url)
                except Exception as exc:
                    outcome["error"] = f"{type(exc).__name__}: {exc}"
                    history.append(outcome)
                    return _summary(
                        goal,
                        _STATUS_FAILED,
                        history,
                        started=started,
                        error=outcome["error"],
                        final_observation=observation,
                    )
                predicate = decision.verification()
                verified = False
                if predicate is not None:
                    verified, _ = BrowserRuntime._verify(predicate, obs)
                status = _STATUS_BLOCKED if obs.challenge else (_STATUS_OK if verified else "unverified")
                outcome.update(
                    dispatched=True,
                    verified=verified,
                    semantic_status=status,
                    url=obs.url,
                    title=obs.title,
                    injection=list(obs.injection),
                )
                history.append(outcome)
                observation = obs
                if obs.challenge:
                    return _summary(
                        goal,
                        _STATUS_BLOCKED,
                        history,
                        started=started,
                        error="a bot wall or challenge was detected; stopping",
                        final_observation=observation,
                    )
                if predicate is not None and not verified and not _optional(decision):
                    return _summary(
                        goal,
                        _STATUS_PARTIAL,
                        history,
                        started=started,
                        error=f"step {index + 1} post-condition not observed",
                        final_observation=observation,
                    )
                continue

            try:
                action = ActionKind(decision.kind)
            except ValueError:
                allowed = ", ".join(kind.value for kind in ActionKind)
                outcome["error"] = f"unsupported action {decision.kind!r}; allowed: {allowed}"
                history.append(outcome)
                return _summary(
                    goal,
                    _STATUS_FAILED,
                    history,
                    started=started,
                    error=outcome["error"],
                    final_observation=observation,
                )
            try:
                prepared = await runtime.prepare_action(
                    tenant,
                    session_id,
                    lease,
                    action,
                    node=decision.node,
                    value=decision.value,
                    sensitive=decision.sensitive,
                    verification=decision.verification(),
                    allow_mutation=decision.allow_mutation,
                )
            except Exception as exc:
                outcome["error"] = f"{type(exc).__name__}: {exc}"
                history.append(outcome)
                return _summary(
                    goal,
                    _STATUS_FAILED,
                    history,
                    started=started,
                    error=outcome["error"],
                    final_observation=observation,
                )

            if prepared.requires_approval:
                ticket = {
                    "action_hash": prepared.action_hash,
                    "approval_id": prepared.approval_id,
                    "kind": prepared.kind,
                    "node": prepared.node,
                    "expiry": prepared.expiry,
                }
                outcome.update(
                    dispatched=False,
                    verified=False,
                    semantic_status=_STATUS_AWAITING_APPROVAL,
                    awaiting_approval=ticket,
                    error="this decision changes remote state and needs an explicit approval",
                )
                history.append(outcome)
                close_session = False
                return _summary(
                    goal,
                    _STATUS_AWAITING_APPROVAL,
                    history,
                    started=started,
                    error=outcome["error"],
                    ticket=ticket,
                    final_observation=observation,
                )

            try:
                result = await runtime.execute_action(
                    tenant,
                    session_id,
                    lease,
                    approval_id=prepared.approval_id,
                    action_hash=prepared.action_hash,
                )
            except Exception as exc:
                outcome["error"] = f"{type(exc).__name__}: {exc}"
                history.append(outcome)
                after = runtime.recovery_report(tenant).get("counts") or {}
                uncertain_now = int(after.get("uncertain_effects", 0)) > int(counts.get("uncertain_effects", 0))
                status = _STATUS_UNCERTAIN if uncertain_now else _STATUS_FAILED
                if uncertain_now:
                    close_session = False
                return _summary(
                    goal,
                    status,
                    history,
                    started=started,
                    error=outcome["error"],
                    recovery=runtime.recovery_report(tenant) if uncertain_now else None,
                    final_observation=observation,
                )

            outcome.update(
                dispatched=result.dispatched,
                verified=result.verified,
                semantic_status=result.semantic_status,
                url=result.url,
                title=result.title,
                warnings=list(result.warnings),
                injection=list(getattr(result, "injection", []) or []),
            )
            history.append(outcome)
            if result.semantic_status == _STATUS_BLOCKED:
                return _summary(
                    goal,
                    _STATUS_BLOCKED,
                    history,
                    started=started,
                    error="a bot wall or challenge was detected; stopping",
                    final_observation=observation,
                )
            if not result.dispatched:
                return _summary(
                    goal,
                    _STATUS_FAILED,
                    history,
                    started=started,
                    error="step did not dispatch",
                    final_observation=observation,
                )
            if _has_predicate_miss(outcome) and not _optional(decision):
                return _summary(
                    goal,
                    _STATUS_PARTIAL,
                    history,
                    started=started,
                    error=f"step {index + 1} post-condition not observed",
                    final_observation=observation,
                )
            try:
                observation = await runtime.observe(tenant, session_id, lease)
            except Exception:
                observation = None

        return _summary(
            goal,
            _STATUS_BUDGET,
            history,
            started=started,
            error=f"decision budget exhausted after {limit} decisions",
            final_observation=observation,
        )
    finally:
        if close_on_finish and close_session:
            try:
                # Never close a session a human is currently driving.
                if await runtime.handoff_state(tenant, session_id, lease) is None:
                    await runtime.close(tenant, session_id, lease)
            except Exception:
                pass
