"""Crash/restart recovery contracts for the browser task journal.

The journal is metadata-only: it never carries leases, approval ids, typed
values, cookies, page content, sensitive action hashes or unredacted URLs.
Restart fences every live lease and approval; an effect or job left in flight
is reported ``uncertain`` and is never replayed automatically.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from weblens.browser.engine import FakeBrowserEngine, VerificationPredicate
from weblens.browser.jobs import TERMINAL, GoalRunner, StepSpec
from weblens.browser.journal import TaskJournal
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserActionRejected, BrowserSessionClosed

TENANT = "tenant-recovery"
OTHER = "tenant-other"
SECRET = "hunter2-super-secret-value"
PAGE_MARKER = "PAGE-CONTENT-MARKER-should-not-be-journaled"


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "cache_enabled": False,
        "allow_private_networks": True,
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_max_steps": 20,
        "browser_verify_timeout_s": 0.0,
        "browser_journal_enabled": True,
        "browser_journal_path": str(tmp_path / "journal.jsonl"),
        "browser_journal_max_entries": 500,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


class FailingEngine(FakeBrowserEngine):
    """Fake engine whose dispatch fails after the intent is journaled."""

    def __init__(self, settings: Settings, fail_kinds: set[str]):
        super().__init__(settings)
        self.fail_kinds = set(fail_kinds)
        self.act_calls = 0

    async def act(self, page, kind, *, node: str = "", value: str = "") -> None:  # type: ignore[no-untyped-def]
        self.act_calls += 1
        if kind.value in self.fail_kinds:
            raise RuntimeError("simulated transport failure after effect started")
        await super().act(page, kind, node=node, value=value)


async def _open(runtime: BrowserRuntime, tenant: str = TENANT):
    return await runtime.create_session(tenant, allowed_domains=["example.com"])


# --- journal unit contracts ----------------------------------------------------


def test_journal_marks_unfinished_effects_uncertain_without_replaying(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path)
    first = journal.effect_intent(
        tenant=TENANT,
        session_id="bs_old",
        action_hash="hash-1",
        kind="click",
        node="#pay",
        origin="https://example.com",
        url="https://example.com/pay?token=SECRET-IN-URL&session=also-secret",
    )
    assert first.startswith("fx_")
    # No outcome recorded: a crash after intent.
    second = journal.effect_intent(
        tenant=TENANT,
        session_id="bs_old",
        action_hash="hash-2",
        kind="type",
        node="#user",
        origin="https://example.com",
        url="https://example.com/login",
    )
    journal.effect_dispatched(second)
    # No terminal outcome either: a crash after the dispatch call started.

    text = path.read_text(encoding="utf-8")
    assert "SECRET-IN-URL" not in text
    assert "also-secret" not in text

    reloaded = TaskJournal(path)
    report = reloaded.recovery_report(TENANT)
    assert report["counts"] == {"uncertain_effects": 2, "interrupted_jobs": 0}
    rows = report["uncertain_effects"]
    assert {row["status"] for row in rows} == {"uncertain"}
    assert {row["kind"] for row in rows} == {"click", "type"}
    assert all(row["recovered"] is True for row in rows)
    assert reloaded.recovery_report(OTHER)["counts"]["uncertain_effects"] == 0

    # A second restart must not inflate counts or turn terminal states back
    # into uncertain ones.
    again = TaskJournal(path)
    assert again.recovery_report(TENANT)["counts"]["uncertain_effects"] == 2


def test_journal_terminal_outcomes_stay_terminal_after_reload(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path)
    for status in ("ok", "unverified", "blocked", "failed"):
        effect_id = journal.effect_intent(
            tenant=TENANT,
            session_id="bs_clean",
            action_hash=f"hash-{status}",
            kind="type",
            node="#x",
        )
        journal.effect_outcome(effect_id, status=status, verified=status == "ok", dispatched=True)

    reloaded = TaskJournal(path)
    assert reloaded.recovery_report(TENANT)["counts"]["uncertain_effects"] == 0


def test_journal_tolerates_torn_final_line_and_bounds_retention(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path, max_entries=20)
    effect_id = journal.effect_intent(
        tenant=TENANT,
        session_id="bs_torn",
        action_hash="hash-torn",
        kind="type",
        node="#x",
    )
    journal.effect_outcome(effect_id, status="ok", verified=False, dispatched=True)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write('{"entry_id": "torn", "entry_type": "effect"')

    reloaded = TaskJournal(path, max_entries=20)
    assert reloaded.recovery_report(TENANT)["counts"]["uncertain_effects"] == 0

    for index in range(60):
        eid = reloaded.effect_intent(
            tenant=TENANT,
            session_id="bs_many",
            action_hash=f"hash-{index}",
            kind="type",
            node=f"#x{index}",
        )
        reloaded.effect_outcome(eid, status="ok", verified=False, dispatched=True)

    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # Compaction keeps the file within the documented soft bound.
    assert len(lines) <= 20 * 4
    final = TaskJournal(path, max_entries=20)
    assert final.recovery_report(TENANT)["counts"]["uncertain_effects"] == 0


# --- runtime integration -------------------------------------------------------


async def test_sensitive_dispatch_journal_contains_no_secret_or_approval(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    try:
        created = await _open(runtime)
        sid, lease = created["session_id"], created["lease"]
        base = "https://example.com/login?token=SECRET-IN-URL&session=also-secret"
        await runtime.navigate(TENANT, sid, lease, base)
        engine.pages[0].text = PAGE_MARKER

        prepared = await runtime.prepare_action(
            TENANT, sid, lease, "type", node="#pass", value=SECRET, sensitive=True
        )
        assert prepared.requires_approval and prepared.approval_id
        result = await runtime.execute_action(
            TENANT,
            sid,
            lease,
            approval_id=prepared.approval_id,
            action_hash=prepared.action_hash,
        )
        assert result.dispatched is True
    finally:
        await runtime.shutdown()

    text = (tmp_path / "journal.jsonl").read_text(encoding="utf-8")
    for forbidden in (
        SECRET,
        created["lease"],
        str(prepared.approval_id),
        str(prepared.action_hash),
        "SECRET-IN-URL",
        "also-secret",
        PAGE_MARKER,
    ):
        assert forbidden not in text

    entries = [json.loads(line) for line in text.splitlines() if line.strip()]
    sensitive = [entry for entry in entries if entry.get("sensitive") is True]
    assert sensitive
    assert all(entry["action_hash"] == "" for entry in sensitive)
    assert all(entry["entry_type"] == "effect" for entry in entries)
    # No cookies or local storage keys exist in the record shape at all.
    allowed_keys = {
        "entry_id",
        "entry_type",
        "tenant",
        "session_id",
        "action_hash",
        "kind",
        "node",
        "origin",
        "url",
        "sensitive",
        "requires_approval",
        "has_predicate",
        "dispatched",
        "verified",
        "status",
        "error",
        "created_at",
        "updated_at",
    }
    assert all(set(entry) <= allowed_keys for entry in entries)


async def test_dispatch_exception_marks_uncertain_and_restart_never_replays(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    engine = FailingEngine(settings, fail_kinds={"type"})
    runtime = BrowserRuntime(settings, adapter=engine)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]
    prepared = await runtime.prepare_action(TENANT, sid, lease, "type", node="#user", value="agent")
    with pytest.raises(RuntimeError):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
    report = runtime.recovery_report(TENANT)
    assert report["counts"]["uncertain_effects"] == 1
    assert engine.act_calls == 1
    await runtime.shutdown()

    # A fresh process/runtime over the same journal.
    settings2 = _settings(tmp_path)
    engine2 = FakeBrowserEngine(settings2)
    runtime2 = BrowserRuntime(settings2, adapter=engine2)
    try:
        report2 = runtime2.recovery_report(TENANT)
        assert report2["counts"]["uncertain_effects"] == 1
        entry = report2["uncertain_effects"][0]
        assert entry["status"] == "uncertain"
        assert entry["kind"] == "type"
        assert entry["dispatched"] is True
        # Nothing was replayed against the new adapter.
        assert engine2.dispatched == []
        # The old session/lease/approval cannot be used after restart.
        with pytest.raises(BrowserSessionClosed):
            await runtime2.execute_action(
                TENANT,
                sid,
                lease,
                approval_id=prepared.approval_id,
                action_hash=prepared.action_hash,
            )
        assert engine2.dispatched == []
        assert runtime2.recovery_report(OTHER)["counts"]["uncertain_effects"] == 0
    finally:
        await runtime2.shutdown()

    settings3 = _settings(tmp_path)
    runtime3 = BrowserRuntime(settings3, adapter=FakeBrowserEngine(settings3))
    try:
        assert runtime3.recovery_report(TENANT)["counts"]["uncertain_effects"] == 1
    finally:
        await runtime3.shutdown()


async def test_clean_verified_unverified_and_blocked_outcomes_are_not_uncertain(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    try:
        created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
        sid, lease = created["session_id"], created["lease"]
        await runtime.navigate(TENANT, sid, lease, "https://example.com/form")
        engine.pages[0].text = "Order confirmed"

        # unverified: dispatch with no predicate
        typed = await runtime.prepare_action(TENANT, sid, lease, "type", node="#user", value="a")
        result = await runtime.execute_action(
            TENANT, sid, lease, approval_id=typed.approval_id, action_hash=typed.action_hash
        )
        assert result.semantic_status == "unverified"

        # ok: dispatch with an observed predicate (approval required because
        # the predicate is part of the consent).
        hovered = await runtime.prepare_action(
            TENANT,
            sid,
            lease,
            "hover",
            node="#go",
            verification=VerificationPredicate(text_contains="Order confirmed"),
        )
        assert hovered.requires_approval
        result = await runtime.execute_action(
            TENANT, sid, lease, approval_id=hovered.approval_id, action_hash=hovered.action_hash
        )
        assert result.verified is True and result.semantic_status == "ok"

        # blocked: a challenge page detected after dispatch
        engine.pages[0].challenge = True
        clicked = await runtime.prepare_action(TENANT, sid, lease, "click", node="#go")
        result = await runtime.execute_action(
            TENANT, sid, lease, approval_id=clicked.approval_id, action_hash=clicked.action_hash
        )
        assert result.semantic_status == "blocked"
    finally:
        await runtime.shutdown()

    reloaded = TaskJournal(tmp_path / "journal.jsonl")
    report = reloaded.recovery_report(TENANT)
    assert report["counts"]["uncertain_effects"] == 0
    statuses = {entry["status"] for entry in reloaded._entries.values()}  # noqa: SLF001 - contract proof
    assert statuses == {"ok", "unverified", "blocked"}


async def test_journal_write_failure_refuses_dispatch_before_adapter_act(tmp_path: Path) -> None:
    bad_path = tmp_path / "journal-as-directory"
    bad_path.mkdir()
    settings = _settings(tmp_path, browser_journal_path=str(bad_path))
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    try:
        created = await _open(runtime)
        sid, lease = created["session_id"], created["lease"]
        prepared = await runtime.prepare_action(TENANT, sid, lease, "type", node="#x", value="v")
        with pytest.raises(BrowserActionRejected, match="journal"):
            await runtime.execute_action(
                TENANT,
                sid,
                lease,
                approval_id=prepared.approval_id,
                action_hash=prepared.action_hash,
            )
        assert engine.dispatched == []
        assert runtime.recovery_report(TENANT)["journal_enabled"] is True
    finally:
        await runtime.shutdown()


async def test_journal_disabled_does_not_write_or_report_enabled(tmp_path: Path) -> None:
    path = tmp_path / "disabled.jsonl"
    settings = _settings(tmp_path, browser_journal_enabled=False, browser_journal_path=str(path))
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    try:
        created = await _open(runtime)
        sid, lease = created["session_id"], created["lease"]
        prepared = await runtime.prepare_action(TENANT, sid, lease, "type", node="#x", value="v")
        result = await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
        assert result.dispatched is True
        report = runtime.recovery_report(TENANT)
        assert report["journal_enabled"] is False
        assert report["counts"] == {"uncertain_effects": 0, "interrupted_jobs": 0}
        assert not path.exists()
    finally:
        await runtime.shutdown()


async def test_goal_runner_journal_lifecycle_and_interrupted_job_recovery(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime = BrowserRuntime(settings, adapter=FakeBrowserEngine(settings))
    runner = GoalRunner(settings, runtime)
    try:
        created = await _open(runtime)
        submitted = runner.submit(
            TENANT,
            created["session_id"],
            created["lease"],
            "GOAL-TEXT-should-not-be-journaled",
            [StepSpec(kind="type", node="#user", value="agent")],
            close_on_finish=False,
        )
        job_id = submitted["job_id"]
        job = runner.get(job_id, TENANT)
        for _ in range(250):
            job = runner.get(job_id, TENANT)
            if job is not None and job.status in TERMINAL:
                break
            await asyncio.sleep(0.01)
        assert job is not None and job.status in TERMINAL
    finally:
        await runtime.shutdown()

    text = (tmp_path / "journal.jsonl").read_text(encoding="utf-8")
    assert "GOAL-TEXT-should-not-be-journaled" not in text
    terminal = TaskJournal(tmp_path / "journal.jsonl")
    assert terminal.interrupted_jobs(TENANT) == []
    assert terminal.recovery_report(TENANT)["counts"]["interrupted_jobs"] == 0

    # A job that was queued/running when the process died is reported as
    # interrupted on the next start, scoped to its tenant, and never resumed.
    terminal.job_start("bj_interrupted", tenant=TENANT, session_id="bs_gone", total_steps=3)
    reloaded = TaskJournal(tmp_path / "journal.jsonl")
    rows = reloaded.interrupted_jobs(TENANT)
    assert len(rows) == 1
    assert rows[0]["entry_id"] == "bj_interrupted"
    assert rows[0]["status"] == "uncertain"
    assert rows[0]["recovered"] is True
    assert rows[0]["error"]
    assert reloaded.interrupted_jobs(OTHER) == []
    assert reloaded.recovery_report(TENANT)["counts"] == {
        "uncertain_effects": 0,
        "interrupted_jobs": 1,
    }
