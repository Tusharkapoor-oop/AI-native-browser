"""Provider-neutral decision loop contracts.

The provider proposes; the runtime remains the only authority. These tests
cover the happy path, approval refusal without self-approval, blocked and
partial stops, bounded budgets, recovery gating, tenant isolation and provider
adapters.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from weblens.browser.decision import (
    CallableProvider,
    Decision,
    DecisionContext,
    ScriptedProvider,
    run_decision_loop,
)
from weblens.browser.engine import ActionKind, FakeBrowserEngine
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserSessionClosed, ProviderError, ProviderReplyError

TENANT = "tenant-decision"
OTHER = "tenant-decision-other"


def _settings(tmp_path: Path, *, journal: bool = False, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "cache_enabled": False,
        "allow_private_networks": True,
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_max_steps": 20,
        "browser_verify_timeout_s": 0.0,
        "browser_journal_enabled": journal,
        "browser_journal_path": str(tmp_path / "journal.jsonl"),
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


class FailingEngine(FakeBrowserEngine):
    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.act_calls = 0

    async def act(self, page, kind, *, node: str = "", value: str = "") -> None:  # type: ignore[no-untyped-def]
        self.act_calls += 1
        raise RuntimeError("simulated crash after dispatch")


async def _setup(
    tmp_path: Path,
    *,
    journal: bool = False,
    tenant: str = TENANT,
    engine: FakeBrowserEngine | None = None,
) -> tuple[BrowserRuntime, FakeBrowserEngine, dict[str, Any]]:
    settings = _settings(tmp_path, journal=journal)
    adapter = engine if engine is not None else FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=adapter)
    created = await runtime.create_session(tenant, allowed_domains=["example.com"])
    return runtime, adapter, created


async def _run(
    runtime: BrowserRuntime,
    created: dict[str, Any],
    provider: Any,
    *,
    tenant: str = TENANT,
    **kwargs: Any,
) -> dict[str, Any]:
    return await run_decision_loop(
        runtime,
        tenant,
        created["session_id"],
        created["lease"],
        "finish the task",
        provider,
        **kwargs,
    )


async def test_done_answer_is_reported_from_decision_and_provider(tmp_path: Path) -> None:
    runtime, _engine, created = await _setup(tmp_path)
    try:
        scripted = ScriptedProvider([{"done": True, "answer": "42 dollars"}])
        scripted_result = await _run(runtime, created, scripted)
        assert scripted_result["status"] == "ok"
        assert scripted_result["answer"] == "42 dollars"

        class AnswerProvider:
            last_answer = "from provider"

            async def decide(self, context: DecisionContext) -> Decision | None:
                return None

        provider_result = await _run(runtime, created, AnswerProvider())
        assert provider_result["answer"] == "from provider"

        plain_result = await _run(runtime, created, ScriptedProvider([]))
        assert plain_result["answer"] == ""
    finally:
        await runtime.shutdown()


async def test_resumed_loop_sees_the_last_executed_action_as_context(tmp_path: Path) -> None:
    runtime, _engine, created = await _setup(tmp_path)
    try:
        sid, lease = created["session_id"], created["lease"]
        prepared = await runtime.prepare_action(TENANT, sid, lease, ActionKind.HOVER, node="#user")
        executed = await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
        assert executed.dispatched is True
        last = await runtime.last_action(TENANT, sid, lease)
        assert last is not None
        assert last["kind"] == "hover" and last["dispatched"] is True
        # The record must never carry typed values or credentials.
        assert "value" not in last and "lease" not in last

        seen: list[DecisionContext] = []

        class CaptureProvider:
            async def decide(self, context: DecisionContext) -> Decision | None:
                seen.append(context)
                return Decision(done=True)

        result = await _run(runtime, created, CaptureProvider())
        assert result["status"] == "ok"
        # Prior context is context only: it is not counted as a decision.
        assert result["decisions"] == 0
        assert seen[0].step == 0
        assert seen[0].last_result is not None
        assert seen[0].last_result["kind"] == "hover"
        assert seen[0].last_result["dispatched"] is True
    finally:
        await runtime.shutdown()


async def test_scripted_provider_completes_navigation_type_and_hover(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        provider = ScriptedProvider(
            [
                {"url": "https://example.com/login"},
                {"kind": "type", "node": "#user", "value": "agent"},
                {"kind": "hover", "node": "#go"},
            ]
        )
        result = await _run(runtime, created, provider)
        assert result["status"] == "ok"
        assert result["decisions"] == 3
        assert [step["kind"] for step in result["steps"]] == ["navigate", "type", "hover"]
        assert result["steps"][0]["dispatched"] is True
        assert result["final_url"] == "https://example.com/login"
        assert provider.calls == 4  # three proposals + the final None
        assert ("type", "#user", "agent") in engine.dispatched
        assert ("hover", "#go", "") in engine.dispatched
    finally:
        await runtime.shutdown()


async def test_click_and_submit_stop_for_approval_without_self_approving(tmp_path: Path) -> None:
    for kind in ("click", "submit"):
        runtime, engine, created = await _setup(tmp_path, tenant=f"{TENANT}-{kind}")
        try:
            provider = ScriptedProvider(
                [
                    {"url": "https://example.com/form"},
                    {"kind": kind, "node": "Buy now", "text_contains": "Order confirmed"},
                    {"kind": "type", "node": "#after", "value": "never"},
                ]
            )
            result = await _run(runtime, created, provider, tenant=f"{TENANT}-{kind}")
            assert result["status"] == "awaiting_approval"
            last = result["steps"][-1]
            assert last["semantic_status"] == "awaiting_approval"
            assert last["dispatched"] is False
            assert last["verified"] is False
            ticket = result["awaiting_approval"]
            assert ticket["approval_id"].startswith("ap_")
            assert ticket["action_hash"]
            assert ticket["expiry"]
            assert ticket["kind"] == kind
            # The loop stopped at the proposal; it neither dispatched it nor
            # asked the provider for the following step.
            assert provider.calls == 2
            assert not any(dispatched_kind == kind for dispatched_kind, _, _ in engine.dispatched)
            assert not any(node == "#after" for _, node, _ in engine.dispatched)
            approvals = await runtime.list_approvals(f"{TENANT}-{kind}")
            assert len(approvals) == 1
            assert approvals[0]["approval_id"] == ticket["approval_id"]
        finally:
            await runtime.shutdown()


async def test_navigation_challenge_is_blocked(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        engine.pages[0].text = "Verify you are human"
        provider = ScriptedProvider([{"url": "https://example.com/challenge"}, {"kind": "hover", "node": "#continue"}])
        result = await _run(runtime, created, provider)
        assert result["status"] == "blocked"
        assert result["steps"][-1]["semantic_status"] == "blocked"
        assert result["steps"][-1]["verified"] is False
        assert provider.calls == 1
        assert not any(node == "#continue" for _, node, _ in engine.dispatched)
    finally:
        await runtime.shutdown()


async def test_navigation_predicate_miss_is_partial_and_hit_is_ok(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        provider = ScriptedProvider([{"url": "https://example.com/", "text_contains": "Required text absent"}])
        miss = await _run(runtime, created, provider)
        assert miss["status"] == "partial"
        assert miss["steps"][-1]["verified"] is False
        assert provider.calls == 1

        engine.pages[0].text = "Welcome to the dashboard"
        provider2 = ScriptedProvider([{"url": "https://example.com/dashboard", "text_contains": "Welcome"}])
        hit = await _run(runtime, created, provider2)
        assert hit["status"] == "ok"
        assert hit["steps"][-1]["verified"] is True
    finally:
        await runtime.shutdown()


async def test_optional_predicate_miss_continues_to_next_decision(tmp_path: Path) -> None:
    runtime, _engine, created = await _setup(tmp_path)
    try:
        provider = ScriptedProvider(
            [
                {
                    "url": "https://example.com/",
                    "text_contains": "Absent",
                    "description": "optional: banner check",
                },
                {"kind": "hover", "node": "#ok"},
            ]
        )
        result = await _run(runtime, created, provider)
        assert result["decisions"] == 2
        assert result["status"] == "partial"
        assert result["steps"][1]["kind"] == "hover"
        assert provider.calls == 3
    finally:
        await runtime.shutdown()


async def test_invalid_decision_kind_and_provider_exception_fail_closed(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        bad = await _run(runtime, created, ScriptedProvider([{"kind": "destroy-everything"}]))
        assert bad["status"] == "failed"
        assert engine.dispatched == []

        class ExplodingProvider:
            async def decide(self, context: DecisionContext) -> Decision | None:
                raise RuntimeError("provider secret-token-should-not-leak")

        boom = await _run(runtime, created, ExplodingProvider())
        assert boom["status"] == "failed"
        assert boom["error"] == "provider failed: RuntimeError"
        assert "secret-token" not in str(boom)
        assert engine.dispatched == []
    finally:
        await runtime.shutdown()


async def test_provider_reply_reason_is_surfaced_but_foreign_messages_stay_hidden(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:

        class MalformedProvider:
            async def decide(self, context: DecisionContext) -> Decision | None:
                raise ProviderReplyError("provider response was not valid JSON " + "x" * 400)

        result = await _run(runtime, created, MalformedProvider())
        assert result["status"] == "failed"
        assert result["error"].startswith("provider failed: ProviderReplyError: provider response was not valid JSON")
        assert len(result["error"]) <= len("provider failed: ProviderReplyError: ") + 200
        assert engine.dispatched == []

        class PlainProviderError:
            async def decide(self, context: DecisionContext) -> Decision | None:
                raise ProviderError("custom provider text may hold sk-secret-value")

        plain = await _run(runtime, created, PlainProviderError())
        assert plain["error"] == "provider failed: ProviderError"
        assert "sk-secret-value" not in str(plain)
    finally:
        await runtime.shutdown()


async def test_unsupported_action_reports_allowed_kinds(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        result = await _run(runtime, created, ScriptedProvider([{"kind": "open", "node": "#x"}]))
        assert result["status"] == "failed"
        assert result["error"].startswith("unsupported action 'open'; allowed: ")
        assert "click" in result["error"] and "navigate" in result["error"]
        assert engine.dispatched == []
        assert result["steps"][0]["dispatched"] is False
    finally:
        await runtime.shutdown()


async def test_callable_provider_handles_sync_and_async_functions(tmp_path: Path) -> None:
    runtime, _engine, created = await _setup(tmp_path)
    try:
        sync_calls: list[int] = []

        def sync_decide(context: DecisionContext) -> dict[str, Any] | None:
            sync_calls.append(context.step)
            if context.step == 0:
                return {"url": "https://example.com/"}
            return None

        sync_provider = CallableProvider(sync_decide)
        sync_result = await _run(runtime, created, sync_provider)
        assert sync_result["status"] == "ok"
        assert sync_result["decisions"] == 1
        assert sync_calls == [0, 1]
        assert sync_provider.calls == 2

        async_calls: list[int] = []

        async def async_decide(context: DecisionContext) -> dict[str, Any] | None:
            async_calls.append(context.step)
            if context.step == 0:
                return {"kind": "hover", "node": "#ok"}
            return None

        async_provider = CallableProvider(async_decide)
        async_result = await _run(runtime, created, async_provider)
        assert async_result["status"] == "ok"
        assert async_result["decisions"] == 1
        assert async_calls == [0, 1]
        assert async_provider.calls == 2
    finally:
        await runtime.shutdown()


async def test_budget_cap_and_close_on_finish(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        provider = ScriptedProvider([{"kind": "hover", "node": f"#x{index}"} for index in range(10)])
        capped = await _run(runtime, created, provider, max_decisions=2)
        assert capped["status"] == "budget_exhausted"
        assert capped["decisions"] == 2
        assert provider.calls == 2
        assert len(engine.dispatched) == 2

        closer = ScriptedProvider([{"url": "https://example.com/"}])
        closed = await _run(runtime, created, closer, close_on_finish=True)
        assert closed["status"] == "ok"
        with pytest.raises(BrowserSessionClosed):
            await runtime.observe(TENANT, created["session_id"], created["lease"])
    finally:
        await runtime.shutdown()


async def test_repeated_identical_step_stalls_instead_of_burning_budget(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path)
    try:
        provider = ScriptedProvider([{"kind": "hover", "node": "#same"} for _ in range(8)])
        stalled = await _run(runtime, created, provider, max_decisions=8)
        assert stalled["status"] == "stalled"
        assert stalled["decisions"] == 4
        assert provider.calls == 4
        assert len(engine.dispatched) == 3
        assert stalled["steps"][-1]["semantic_status"] == "stalled"
        assert stalled["steps"][-1]["dispatched"] is False
        assert "repeated the same step" in stalled["error"]
    finally:
        await runtime.shutdown()


async def test_recovery_gate_pauses_until_acknowledged(tmp_path: Path) -> None:
    runtime, engine, created = await _setup(tmp_path, journal=True)
    try:
        assert runtime.journal is not None
        effect_id = runtime.journal.effect_intent(
            tenant=TENANT,
            session_id="bs_old",
            action_hash="hash-old",
            kind="type",
            node="#x",
            origin="https://example.com",
            url="https://example.com/",
        )
        runtime.journal.effect_outcome(effect_id, status="uncertain", verified=False, dispatched=True)

        blocked_provider = ScriptedProvider([{"url": "https://example.com/"}])
        paused = await _run(runtime, created, blocked_provider)
        assert paused["status"] == "needs_review"
        assert paused["steps"] == []
        assert paused["dispatched"] is False
        assert paused["recovery"]["counts"]["uncertain_effects"] == 1
        assert blocked_provider.calls == 0
        assert engine.pages[0].url == "about:blank"

        allowed_provider = ScriptedProvider([{"url": "https://example.com/"}])
        allowed = await _run(runtime, created, allowed_provider, review_acknowledged=True)
        assert allowed["status"] == "ok"
        assert allowed_provider.calls == 2
    finally:
        await runtime.shutdown()


async def test_interrupted_job_also_triggers_recovery_gate(tmp_path: Path) -> None:
    settings = _settings(tmp_path, journal=True)
    from weblens.browser.journal import TaskJournal

    journal = TaskJournal(tmp_path / "journal.jsonl")
    journal.job_start("bj_interrupted", tenant=TENANT, session_id="bs_gone", total_steps=2)
    # A new runtime loading the journal marks the queued job uncertain.
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings))
    try:
        created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
        paused = await _run(runtime, created, ScriptedProvider([{"url": "https://example.com/"}]))
        assert paused["status"] == "needs_review"
        assert paused["recovery"]["counts"]["interrupted_jobs"] == 1
        assert paused["recovery"]["interrupted_jobs"][0]["entry_id"] == "bj_interrupted"
    finally:
        await runtime.shutdown()


async def test_recovery_gate_is_tenant_scoped(tmp_path: Path) -> None:
    runtime, _engine, _created_a = await _setup(tmp_path, journal=True)
    try:
        assert runtime.journal is not None
        effect_id = runtime.journal.effect_intent(
            tenant=TENANT,
            session_id="bs_old",
            action_hash="hash-a",
            kind="type",
            node="#x",
        )
        runtime.journal.effect_outcome(effect_id, status="uncertain", verified=False, dispatched=True)

        other = await runtime.create_session(OTHER, allowed_domains=["example.com"])
        other_provider = ScriptedProvider([{"url": "https://example.com/"}])
        result = await _run(runtime, other, other_provider, tenant=OTHER)
        assert result["status"] == "ok"
        assert "recovery" not in result
        assert runtime.recovery_report(OTHER)["counts"]["uncertain_effects"] == 0
        assert runtime.recovery_report(TENANT)["counts"]["uncertain_effects"] == 1
    finally:
        await runtime.shutdown()


async def test_adapter_failure_during_loop_returns_uncertain_and_blocks_next_run(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, journal=True)
    engine = FailingEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    try:
        created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
        provider = ScriptedProvider([{"kind": "type", "node": "#x", "value": "v"}])
        result = await _run(runtime, created, provider)
        assert result["status"] == "uncertain"
        assert result["recovery"]["counts"]["uncertain_effects"] == 1
        assert engine.act_calls == 1

        # The next run is paused for review rather than replaying the effect.
        provider2 = ScriptedProvider([{"kind": "type", "node": "#x", "value": "v"}])
        again = await _run(runtime, created, provider2)
        assert again["status"] == "needs_review"
        assert provider2.calls == 0
        assert engine.act_calls == 1
    finally:
        await runtime.shutdown()


async def test_provider_only_sees_redacted_observation_and_no_lease(tmp_path: Path) -> None:
    runtime, _engine, created = await _setup(tmp_path)
    try:
        seen: list[DecisionContext] = []

        async def inspect(context: DecisionContext) -> None:
            seen.append(context)
            return None

        await _run(runtime, created, CallableProvider(inspect))
        assert len(seen) == 1
        text = repr(seen[0])
        assert created["lease"] not in text
        assert created["session_id"] not in text
    finally:
        await runtime.shutdown()
