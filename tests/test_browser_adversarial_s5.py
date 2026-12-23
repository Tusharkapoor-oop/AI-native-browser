"""Adversarial Stage-5 tests for the governed browser runtime and its journal.

Each test states a contract the production code claims for itself (journal
docstring, decision-loop docstring, runtime policy comments) and attacks it. A
failure is a suspected production defect, not a test bug: the docstring of every
failing test names the file and line it disputes.

Angles not covered by the existing browser suites: hostile free-form journal
fields, non-UTF-8 input, fragment-borne URL secrets, secret elements typed into
without the ``sensitive`` flag, retention/compaction against unreviewed
uncertain effects, multi-writer journals, unusable journal paths, untyped
provider input, and ``close_on_finish`` on the paused paths.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from weblens.browser.decision import ScriptedProvider, run_decision_loop
from weblens.browser.engine import FakeBrowserEngine, FakePage
from weblens.browser.jobs import GoalRunner, StepSpec
from weblens.browser.journal import TaskJournal
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserActionRejected, BrowserError

TENANT = "tenant-s5"
OTHER = "tenant-s5-other"
SECRET = "hunter2-super-secret-value"
_LIVE: list[BrowserRuntime] = []


class _Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class PreDispatchErrorEngine(FakeBrowserEngine):
    """Fails before touching the page, exactly like ``engine._resolve_target``."""

    async def act(self, page: FakePage, kind: Any, *, node: str = "", value: str = "") -> None:
        raise ValueError(f"element ref {node!r} is not present in the current document")


class LeakyErrorEngine(FakeBrowserEngine):
    """Adapter whose exception text echoes the typed value, like a driver would."""

    async def act(self, page: FakePage, kind: Any, *, node: str = "", value: str = "") -> None:
        raise RuntimeError(f"transport failed while typing {value}")


class ScreenshotEngine(FakeBrowserEngine):
    async def screenshot(self, page: FakePage) -> bytes:
        return b"\x89PNG\r\n\x1a\n"


class FailsOnActEngine(FakeBrowserEngine):
    async def act(self, page: FakePage, kind: Any, *, node: str = "", value: str = "") -> None:
        raise RuntimeError("transport died")


@pytest.fixture(autouse=True)
async def _shutdown_runtimes() -> Iterator[None]:
    yield
    while _LIVE:
        with contextlib.suppress(Exception):
            await _LIVE.pop().shutdown()


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "cache_enabled": False,
        "allow_private_networks": True,
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_max_steps": 20,
        "browser_verify_timeout_s": 0.0,
        "browser_journal_enabled": True,
        "browser_journal_path": str(tmp_path / "journal.jsonl"),
        "browser_journal_max_entries": 20,
        "cache_dir": tmp_path / "cache",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


async def _open(runtime: BrowserRuntime, tenant: str = TENANT) -> tuple[str, str]:
    created = await runtime.create_session(tenant, allowed_domains=["example.com"])
    return created["session_id"], created["lease"]


async def _env(
    tmp_path: Path, *, engine: Any = None, clock: Any = None, **overrides: Any
) -> tuple[BrowserRuntime, Any, str, str]:
    """Runtime + adapter + one open session; torn down by the autouse fixture."""
    settings = _settings(tmp_path, **overrides)
    adapter = engine(settings) if engine is not None else FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=adapter, clock=clock)
    _LIVE.append(runtime)
    sid, lease = await _open(runtime)
    return runtime, adapter, sid, lease


async def _loop(
    runtime: BrowserRuntime, sid: str, lease: str, decisions: list[Any], *, tenant: str = TENANT, **kwargs: Any
) -> dict[str, Any]:
    return await run_decision_loop(runtime, tenant, sid, lease, "goal", ScriptedProvider(decisions), **kwargs)


async def _settle(runner: GoalRunner, job_id: str, tenant: str = TENANT) -> Any:
    for _ in range(250):
        job = runner.get(job_id, tenant)
        if job is not None and job.status not in {"queued", "running"}:
            return job
        await asyncio.sleep(0.01)
    raise AssertionError("job did not settle")


def _journal_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


# --- 1. journal secrecy under hostile input -------------------------------------


def test_journal_bounds_and_sanitises_hostile_free_form_fields(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    TaskJournal(path).effect_intent(
        tenant="t\nFAKE-TENANT",
        session_id='bs\r\n{"entry_id":"injected"}',
        action_hash="h",
        kind="type",
        node="a\nb\x00c\x7fd" + "Z" * 500,
        origin="https://example.com",
        url="https://example.com/p?token=SECRET-Q&keep=1",
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, "a newline in a field forged a second journal record"
    row = json.loads(lines[0])
    assert row["tenant"] == "tFAKE-TENANT"
    assert not any(ch in row["node"] for ch in ("\n", "\x00", "\x7f"))
    assert len(row["node"]) == 200
    assert "SECRET-Q" not in lines[0]
    assert "token=REDACTED" in row["url"]


async def test_sensitive_dispatch_journal_carries_no_lease_approval_value_or_hash(tmp_path: Path) -> None:
    runtime, engine, sid, lease = await _env(tmp_path)
    await runtime.navigate(TENANT, sid, lease, "https://example.com/login?token=Q-SECRET&sid=S-SECRET")
    engine.pages[0].elements = [
        {"ref": "e1", "selector": "#pw", "name": "password", "input_type": "password", "value": "x"}
    ]
    prepared = await runtime.prepare_action(
        TENANT, sid, lease, "type", node="#pw-日本語-.*[a-z]+", value=SECRET, sensitive=True
    )
    result = await runtime.execute_action(
        TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
    )
    assert result.dispatched is True
    text = _journal_text(tmp_path / "journal.jsonl")
    for forbidden in (SECRET, lease, str(prepared.approval_id), str(prepared.action_hash), "Q-SECRET", "S-SECRET"):
        assert forbidden not in text
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert rows and all(row["action_hash"] == "" for row in rows if row["sensitive"])
    assert all(row["entry_type"] == "effect" for row in rows)


async def test_journal_url_must_not_store_a_fragment_token(tmp_path: Path) -> None:
    """redact_url() rewrites only the query (net/client.py:201-221), so an OAuth
    implicit-flow fragment token is journaled verbatim (journal.py:208)."""
    runtime, _engine, sid, lease = await _env(tmp_path)
    await runtime.navigate(TENANT, sid, lease, "https://example.com/cb#access_token=FRAGMENT-SECRET")
    prepared = await runtime.prepare_action(TENANT, sid, lease, "hover", node="#x")
    await runtime.execute_action(TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash)
    assert "FRAGMENT-SECRET" not in _journal_text(tmp_path / "journal.jsonl")


async def test_prepare_action_rejects_a_non_utf8_node_with_a_typed_error(tmp_path: Path) -> None:
    """_digest (runtime.py:245-246, called from prepare_action at runtime.py:1011)
    encodes the node with a strict utf-8 codec, so a lone surrogate escapes as a
    raw UnicodeEncodeError - the failure mode _token_matches (runtime.py:216-229)
    exists to prevent."""
    runtime, _engine, sid, lease = await _env(tmp_path)
    with pytest.raises(BrowserError):
        await runtime.prepare_action(TENANT, sid, lease, "type", node="bad\ud800node", value="v")


async def test_journal_write_failure_for_an_unencodable_url_fails_closed(tmp_path: Path) -> None:
    runtime, engine, sid, lease = await _env(tmp_path)
    engine.pages[0].url = "https://example.com/x#\ud800"
    prepared = await runtime.prepare_action(TENANT, sid, lease, "hover", node="#x")
    with pytest.raises(BrowserActionRejected, match="could not journal"):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
    assert engine.dispatched == []
    assert runtime.recovery_report(TENANT)["counts"]["uncertain_effects"] == 0


async def test_typing_into_a_secret_element_is_gated_and_never_echoed(tmp_path: Path) -> None:
    """prepare_action (runtime.py:961-975) resolves elements for is_mutating but
    never consults is_secret_element: a password field typed into without the
    sensitive flag is neither approval-gated nor redacted in the preview."""
    runtime, engine, sid, lease = await _env(tmp_path)
    engine.pages[0].elements = [
        {"ref": "e1", "selector": "#password", "name": "password", "input_type": "password", "value": "x"}
    ]
    prepared = await runtime.prepare_action(TENANT, sid, lease, "type", node="#password", value=SECRET)
    assert prepared.requires_approval is True, "typing into a password field is not approval-gated"
    assert SECRET not in json.dumps(prepared.to_dict()), "the typed secret is echoed in the preview"
    assert engine.dispatched == []


# --- 2. crash / restart edges ---------------------------------------------------


def test_restart_twice_counts_an_interrupted_job_and_effect_once_each(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path)
    journal.effect_intent(tenant=TENANT, session_id="bs", action_hash="h", kind="click", node="#pay")
    journal.job_start("bj_1", tenant=TENANT, session_id="bs", total_steps=2)
    for _ in range(2):
        report = TaskJournal(path).recovery_report(TENANT)
        assert report["counts"] == {"uncertain_effects": 1, "interrupted_jobs": 1}
        rows = report["uncertain_effects"] + report["interrupted_jobs"]
        assert all(row["recovered"] is True and row["error"] for row in rows)


def test_duplicate_out_of_order_record_reopens_a_resolved_effect(tmp_path: Path) -> None:
    """journal.py:98 keeps the last line per entry_id, so a stale duplicate of an
    earlier lifecycle record reopens a resolved effect and gates the tenant."""
    path = tmp_path / "journal.jsonl"
    rows = [
        {"entry_id": "fx_1", "entry_type": "effect", "tenant": TENANT, "status": "intent", "updated_at": 1.0},
        {"entry_id": "fx_1", "entry_type": "effect", "tenant": TENANT, "status": "ok", "updated_at": 2.0},
        {"entry_id": "fx_1", "entry_type": "effect", "tenant": TENANT, "status": "intent", "updated_at": 0.5},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    report = TaskJournal(path).recovery_report(TENANT)
    assert report["counts"]["uncertain_effects"] == 1
    assert report["uncertain_effects"][0]["recovered"] is True


def test_compaction_must_not_evict_an_unreviewed_uncertain_effect(tmp_path: Path) -> None:
    """journal.py:134-136 trims every terminal status and ``uncertain`` is in
    _TERMINAL (journal.py:33), so ordinary traffic silently clears a needs_review
    gate the operator never acknowledged."""
    path = tmp_path / "journal.jsonl"
    ticks = iter(range(1, 100_000))
    journal = TaskJournal(path, max_entries=20, clock=lambda: float(next(ticks)))
    effect_id = journal.effect_intent(tenant=TENANT, session_id="bs_old", action_hash="h0", kind="click", node="#pay")
    journal.effect_outcome(effect_id, status="uncertain", verified=False, dispatched=True)
    for index in range(60):
        row = journal.effect_intent(
            tenant=TENANT, session_id="bs_new", action_hash=f"h{index}", kind="hover", node=f"#n{index}"
        )
        journal.effect_outcome(row, status="ok", verified=True, dispatched=True)
    report = TaskJournal(path, max_entries=20).recovery_report(TENANT)
    assert report["counts"]["uncertain_effects"] == 1, "an unreviewed uncertain effect was evicted"


def test_retention_cap_must_bound_unfinished_entries(tmp_path: Path) -> None:
    """journal.py:134 keeps every non-terminal entry, so the documented retention
    cap (journal.py:10-12) never applies to a run of unfinished effects."""
    path = tmp_path / "journal.jsonl"
    journal = TaskJournal(path, max_entries=20)
    for index in range(100):
        journal.effect_intent(tenant=TENANT, session_id="bs", action_hash=f"h{index}", kind="type", node=f"#n{index}")
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) <= 20 * 4


def test_a_second_journal_instance_must_not_destroy_another_workers_inflight_effect(tmp_path: Path) -> None:
    """Two TaskJournal objects over one path each compact from their own view
    (journal.py:130-148), so a second worker's compaction deletes the first
    worker's in-flight record and nothing is ever reported uncertain."""
    path = tmp_path / "journal.jsonl"
    worker_a = TaskJournal(path, max_entries=20)
    worker_a.effect_intent(tenant=TENANT, session_id="bs-a", action_hash="ha", kind="click", node="#pay")
    worker_b = TaskJournal(path, max_entries=20)
    for index in range(60):
        row = worker_b.effect_intent(
            tenant=TENANT, session_id="bs-b", action_hash=f"h{index}", kind="hover", node=f"#n{index}"
        )
        worker_b.effect_outcome(row, status="ok", verified=True, dispatched=True)
    report = TaskJournal(path, max_entries=20).recovery_report(TENANT)
    assert report["counts"]["uncertain_effects"] == 1, "another worker's in-flight effect was lost"


async def test_unusable_journal_path_must_be_visible_in_the_recovery_report(tmp_path: Path) -> None:
    """runtime.py:322-326 promises an unopenable journal is visible in the recovery
    report, but journal.py:71-77 swallows the OSError: the runtime builds a
    healthy-looking journal and reports journal_error == ""."""
    blocked = tmp_path / "journal-as-directory"
    blocked.mkdir()
    runtime, _engine, _sid, _lease = await _env(tmp_path, browser_journal_path=str(blocked))
    report = runtime.recovery_report(TENANT)
    assert report["journal_error"], "an unusable journal path is reported as healthy"
    assert report["journal_enabled"] is True


async def test_journal_under_a_regular_file_fails_closed_before_dispatch(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    runtime, engine, sid, lease = await _env(tmp_path, browser_journal_path=str(blocker / "journal.jsonl"))
    prepared = await runtime.prepare_action(TENANT, sid, lease, "type", node="#x", value="v")
    with pytest.raises(BrowserActionRejected, match="journal"):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
    assert engine.dispatched == []
    assert runtime.recovery_report(TENANT)["counts"]["uncertain_effects"] == 0


async def test_default_journal_path_resolves_under_cache_dir(tmp_path: Path) -> None:
    runtime, _engine, sid, lease = await _env(tmp_path, browser_journal_path="")
    assert runtime.journal is not None
    assert runtime.journal.path == tmp_path / "cache" / "browser_journal.jsonl"
    prepared = await runtime.prepare_action(TENANT, sid, lease, "hover", node="#x")
    await runtime.execute_action(TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash)
    assert (tmp_path / "cache" / "browser_journal.jsonl").is_file()


# --- 3. recovery gate -----------------------------------------------------------


async def test_a_failed_dispatch_for_one_tenant_does_not_gate_another(tmp_path: Path) -> None:
    runtime, _engine, sid_a, lease_a = await _env(tmp_path, engine=FailsOnActEngine)
    first = await _loop(runtime, sid_a, lease_a, [{"kind": "type", "node": "#x", "value": "v"}])
    assert first["status"] == "uncertain"
    assert (await _loop(runtime, sid_a, lease_a, [{"url": "https://example.com/"}]))["status"] == "needs_review"

    sid_b, lease_b = await _open(runtime, OTHER)
    other = await _loop(runtime, sid_b, lease_b, [{"url": "https://example.com/"}], tenant=OTHER)
    assert other["status"] == "ok"
    assert runtime.recovery_report(OTHER)["counts"]["uncertain_effects"] == 0


async def test_review_acknowledged_clears_a_gate_held_by_an_interrupted_job(tmp_path: Path) -> None:
    TaskJournal(tmp_path / "journal.jsonl").job_start("bj_gone", tenant=TENANT, session_id="bs_gone", total_steps=2)
    runtime, _engine, sid, lease = await _env(tmp_path)
    paused = await _loop(runtime, sid, lease, [{"url": "https://example.com/"}])
    assert paused["status"] == "needs_review"
    assert paused["recovery"]["counts"]["interrupted_jobs"] == 1
    allowed = await _loop(runtime, sid, lease, [{"url": "https://example.com/"}], review_acknowledged=True)
    assert allowed["status"] == "ok"


async def test_a_pre_dispatch_adapter_error_must_not_become_an_uncertain_effect(tmp_path: Path) -> None:
    """runtime.py:1334-1336 records *any* adapter exception as a dispatched
    uncertain effect, including engine.py:662-672's local "ref not present" check
    that runs before the page is touched - so a local validation error gates the
    tenant as a possibly-committed remote effect."""
    runtime, _engine, sid, lease = await _env(tmp_path, engine=PreDispatchErrorEngine)
    prepared = await runtime.prepare_action(TENANT, sid, lease, "hover", node="e999")
    with pytest.raises(ValueError):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
    report = runtime.recovery_report(TENANT)
    assert report["counts"]["uncertain_effects"] == 0, "a local error was journaled as a remote effect"
    assert (await _loop(runtime, sid, lease, [{"url": "https://example.com/"}]))["status"] == "ok"


# --- 4. decision loop -----------------------------------------------------------


async def test_a_non_string_predicate_must_not_escape_the_loop(tmp_path: Path) -> None:
    """decision.py:346-349 calls _verify with no handler and the outer try
    (decision.py:276) has no except, so a provider-supplied non-string predicate
    raises out of a loop documented as bounded and fail-closed."""
    runtime, _engine, sid, lease = await _env(tmp_path)
    result = await _loop(runtime, sid, lease, [{"url": "https://example.com/", "text_contains": 12345}])
    assert result["status"] == "failed"


async def test_invalid_and_reserved_kinds_fail_closed_without_dispatch(tmp_path: Path) -> None:
    runtime, engine, sid, lease = await _env(tmp_path)
    for kind in ("destroy-everything", "navigate", "close", ""):
        result = await _loop(runtime, sid, lease, [{"kind": kind, "node": "#x"}])
        assert result["status"] == "failed", kind
        assert result["dispatched"] is False
    assert engine.dispatched == []


async def test_provider_returning_a_non_decision_object_fails_closed(tmp_path: Path) -> None:
    runtime, engine, sid, lease = await _env(tmp_path)
    for raw in ([{"kind": "hover"}], "click", 7):
        result = await _loop(runtime, sid, lease, [raw])
        assert result["status"] == "failed"
        assert result["error"] == "provider failed: TypeError"
    assert engine.dispatched == []


async def test_empty_provider_and_a_single_decision_budget(tmp_path: Path) -> None:
    runtime, _engine, sid, lease = await _env(tmp_path)
    idle = await _loop(runtime, sid, lease, [])
    assert idle["status"] == "ok" and idle["decisions"] == 0 and idle["dispatched"] is False

    two = [{"kind": "hover", "node": "#a"}, {"kind": "hover", "node": "#b"}]
    capped = await _loop(runtime, sid, lease, two, max_decisions=1)
    assert capped["status"] == "budget_exhausted" and capped["decisions"] == 1

    approval = await _loop(runtime, sid, lease, [{"kind": "click", "node": "#pay"}], max_decisions=1)
    assert approval["status"] == "awaiting_approval"


async def test_step_kind_must_record_what_was_dispatched(tmp_path: Path) -> None:
    """decision.py:180 records decision.kind even when decision.url makes the loop
    navigate instead (decision.py:332), so the history claims a submit dispatched
    while the adapter saw nothing."""
    runtime, engine, sid, lease = await _env(tmp_path)
    result = await _loop(runtime, sid, lease, [{"kind": "submit", "node": "#pay", "url": "https://example.com/x"}])
    assert engine.dispatched == []
    assert result["steps"][0]["kind"] == "navigate"


async def test_close_on_finish_must_not_invalidate_the_ticket_it_returns(tmp_path: Path) -> None:
    """decision.py:512-517 closes the session in a finally on every path inside the
    try, including awaiting_approval - the ticket it just returned is dead."""
    runtime, _engine, sid, lease = await _env(tmp_path)
    result = await _loop(runtime, sid, lease, [{"kind": "click", "node": "#pay"}], close_on_finish=True)
    assert result["status"] == "awaiting_approval"
    ticket = result["awaiting_approval"]
    dispatched = await runtime.execute_action(
        TENANT, sid, lease, approval_id=ticket["approval_id"], action_hash=ticket["action_hash"]
    )
    assert dispatched.dispatched is True


async def test_close_on_finish_must_not_close_a_session_under_takeover(tmp_path: Path) -> None:
    """jobs.py:394-410 refuses to close a session a human is driving; the decision
    loop's finally (decision.py:512-517) closes it and discards their work."""
    runtime, _engine, sid, lease = await _env(tmp_path)
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    result = await _loop(runtime, sid, lease, [{"url": "https://example.com/"}], close_on_finish=True)
    assert result["status"] == "awaiting_human"
    assert await runtime.handoff_state(TENANT, sid, lease) is not None


async def test_needs_review_leaves_the_session_open(tmp_path: Path) -> None:
    runtime, _engine, sid, lease = await _env(tmp_path)
    assert runtime.journal is not None
    effect_id = runtime.journal.effect_intent(
        tenant=TENANT, session_id="bs_old", action_hash="h", kind="click", node="#pay"
    )
    runtime.journal.effect_outcome(effect_id, status="uncertain", verified=False, dispatched=True)
    result = await _loop(runtime, sid, lease, [{"url": "https://example.com/"}], close_on_finish=True)
    assert result["status"] == "needs_review"
    assert len(await runtime.list_sessions(TENANT)) == 1


async def test_a_failed_dispatch_step_is_recorded_in_history(tmp_path: Path) -> None:
    runtime, _engine, sid, lease = await _env(tmp_path, engine=FailsOnActEngine)
    result = await _loop(runtime, sid, lease, [{"kind": "type", "node": "#x", "value": "v"}])
    assert result["status"] == "uncertain"
    assert result["decisions"] == 1
    assert result["steps"][0]["error"].startswith("RuntimeError")


# --- 5. approval / handoff ------------------------------------------------------


async def test_a_dispatch_refused_by_a_takeover_writes_no_journal_effect(tmp_path: Path) -> None:
    runtime, engine, sid, lease = await _env(tmp_path)
    prepared = await runtime.prepare_action(TENANT, sid, lease, "type", node="#x", value="v")
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )
    assert engine.dispatched == []
    assert _journal_text(tmp_path / "journal.jsonl") == ""


async def test_a_takeover_timeout_clears_the_ticket_and_advances_the_epoch(tmp_path: Path) -> None:
    clock = _Clock()
    runtime, _engine, sid, lease = await _env(tmp_path, clock=clock, browser_handoff_ttl_s=10.0)
    prepared = await runtime.prepare_action(TENANT, sid, lease, "click", node="#pay")
    assert prepared.requires_approval is True
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    assert await runtime.list_approvals(TENANT) == []

    clock.now += 11.0
    assert await runtime.handoff_state(TENANT, sid, lease) is None
    assert (await runtime.list_sessions(TENANT))[0]["epoch"] == 3
    with pytest.raises(BrowserActionRejected):
        await runtime.execute_action(
            TENANT, sid, lease, approval_id=prepared.approval_id, action_hash=prepared.action_hash
        )


async def test_screenshot_must_be_refused_during_a_manual_takeover(tmp_path: Path) -> None:
    """runtime.py:891-914 is the only agent operation that skips
    _check_not_handed_off, so the agent can capture pixels of the page a human is
    logging into - the one moment a credential is on screen."""
    runtime, _engine, sid, lease = await _env(tmp_path, engine=ScreenshotEngine)
    await runtime.begin_handoff(TENANT, sid, lease, "login")
    with pytest.raises(BrowserActionRejected):
        await runtime.screenshot(TENANT, sid, lease)


# --- 6. goal runner -------------------------------------------------------------


async def test_job_error_text_must_not_carry_a_typed_value_into_the_journal(tmp_path: Path) -> None:
    """jobs.py:262-264 stores the raw exception text as job.error and jobs.py:278-283
    journals it verbatim (journal.py:271-276), so an adapter exception echoing the
    typed value writes the secret to disk even though journal.py:1-8 promises typed
    values are never stored."""
    runtime, _engine, sid, lease = await _env(tmp_path, engine=LeakyErrorEngine)
    runner = GoalRunner(runtime.s, runtime)
    submitted = runner.submit(
        TENANT, sid, lease, "goal", [StepSpec(kind="type", node="#pw", value=SECRET)], close_on_finish=False
    )
    job = await _settle(runner, submitted["job_id"])
    assert job.status == "failed"
    assert SECRET not in _journal_text(tmp_path / "journal.jsonl")


async def test_concurrent_double_submit_of_one_approval_dispatches_once(tmp_path: Path) -> None:
    runtime, engine, sid, lease = await _env(tmp_path)
    prepared = await runtime.prepare_action(TENANT, sid, lease, "click", node="#pay")
    args = (TENANT, sid, lease)
    kwargs = {"approval_id": prepared.approval_id, "action_hash": prepared.action_hash}
    results = await asyncio.gather(
        runtime.execute_action(*args, **kwargs),
        runtime.execute_action(*args, **kwargs),
        return_exceptions=True,
    )
    assert sum(1 for row in results if not isinstance(row, BaseException)) == 1
    assert len(engine.dispatched) == 1
    assert runtime.recovery_report(TENANT)["counts"]["uncertain_effects"] == 0
