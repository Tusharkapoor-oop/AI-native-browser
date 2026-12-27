"""Tests for the one-call goal runner (`weblens agent` / `browser_agent_run`).

The runner is a thin product layer over ``run_decision_loop``: it must report
an unconfigured LLM clearly, create nothing in that case, keep every runtime
rule (approval, challenge stop, session lifecycle) and never leak the API key.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from weblens import cli
from weblens.browser import agent
from weblens.browser.agent import AgentNotConfigured, provider_environment, provider_from_env, run_agent_goal
from weblens.browser.decision import Decision, DecisionContext, ScriptedProvider
from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserSessionClosed
from weblens.mcp_server import build_server
from weblens.service import WebLens

TENANT = "tenant-agent"


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "cache_enabled": False,
        "allow_private_networks": True,
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_max_steps": 20,
        "browser_verify_timeout_s": 0.0,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


async def _runtime(tmp_path: Path) -> tuple[BrowserRuntime, FakeBrowserEngine]:
    settings = _settings(tmp_path)
    adapter = FakeBrowserEngine(settings)
    return BrowserRuntime(settings, adapter=adapter), adapter


# --------------------------- provider environment ---------------------------


def test_provider_environment_reports_config_without_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "WEBLENS_LLM_BASE_URL",
        "WEBLENS_LLM_MODEL",
        "WEBLENS_LLM_API_KEY",
        "WEBLENS_LLM_PROMPT_FORMAT",
    ):
        monkeypatch.delenv(name, raising=False)
    assert provider_environment() == {
        "configured": False,
        "base_url": "",
        "model": "",
        "api_key_set": False,
        "prompt_format": "text",
    }
    with pytest.raises(AgentNotConfigured):
        provider_from_env()

    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    monkeypatch.setenv("WEBLENS_LLM_API_KEY", "sk-secret-value")
    info = provider_environment()
    assert info == {
        "configured": True,
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "api_key_set": True,
        "prompt_format": "text",
    }
    assert "sk-secret-value" not in json.dumps(info)

    # Credentials or tokens pasted into the URL must not leak through diagnostics.
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "https://user:pass@llm.example.test/v1?api_key=sk-in-url#frag")
    monkeypatch.setenv("WEBLENS_LLM_PROMPT_FORMAT", "JSON")
    sanitized = provider_environment()
    assert sanitized["base_url"] == "https://llm.example.test/v1"
    assert sanitized["prompt_format"] == "json"
    dumped = json.dumps(sanitized)
    assert "sk-secret-value" not in dumped
    assert "sk-in-url" not in dumped
    assert "user:pass" not in dumped


# ------------------------------- run_agent_goal ------------------------------


async def test_not_configured_returns_clear_status_and_creates_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("WEBLENS_LLM_BASE_URL", "WEBLENS_LLM_MODEL", "WEBLENS_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    class ExplodingRuntime:
        async def create_session(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a session must not be created when the LLM is not configured")

    result = await run_agent_goal(ExplodingRuntime(), TENANT, "read example.com", close_on_finish=True)
    assert result["status"] == "not_configured"
    assert "WEBLENS_LLM_BASE_URL" in result["error"]
    assert "WEBLENS_LLM_MODEL" in result["error"]
    assert result["llm"]["configured"] is False


async def test_empty_goal_is_rejected(tmp_path: Path) -> None:
    runtime, _engine = await _runtime(tmp_path)
    try:
        result = await run_agent_goal(runtime, TENANT, "   ", provider=ScriptedProvider([]))
        assert result["status"] == "failed"
        assert "goal" in result["error"]
    finally:
        await runtime.shutdown()


async def test_scripted_goal_runs_from_start_url_and_closes_created_session(tmp_path: Path) -> None:
    runtime, engine = await _runtime(tmp_path)
    tenant = f"{TENANT}-ok"
    try:
        provider = ScriptedProvider(
            [
                {"kind": "hover", "node": "#go"},
                {"url": "https://example.com/done", "url_contains": "/done"},
            ]
        )
        result = await run_agent_goal(
            runtime,
            tenant,
            "finish the task",
            url="https://example.com/start",
            allowed_domains=["example.com"],
            provider=provider,
            max_decisions=5,
            close_on_finish=True,
        )
        assert result["status"] == "ok"
        assert result["created_session"] is True
        assert result["session_open"] is False
        assert result["start_url"] == "https://example.com/start"
        assert result["result"]["decisions"] == 2
        assert result["result"]["final_url"] == "https://example.com/done"
        assert ("hover", "#go", "") in engine.dispatched
        assert await runtime.list_sessions(tenant) == []
        with pytest.raises(BrowserSessionClosed):
            await runtime.observe(tenant, result["session_id"], result["lease"])
    finally:
        await runtime.shutdown()


async def test_goal_runner_surfaces_the_model_answer(tmp_path: Path) -> None:
    runtime, _engine = await _runtime(tmp_path)
    tenant = f"{TENANT}-answer"

    class AnswerProvider:
        model = "answer-model"
        last_answer = "$45"

        async def decide(self, context: DecisionContext) -> Decision | None:
            return None

    try:
        result = await run_agent_goal(
            runtime,
            tenant,
            "what is the price of Quiet Machines?",
            provider=AnswerProvider(),
            close_on_finish=True,
        )
        assert result["status"] == "ok"
        assert result["answer"] == "$45"
        assert result["result"]["answer"] == "$45"
    finally:
        await runtime.shutdown()


async def test_approval_pauses_and_keeps_session_open(tmp_path: Path) -> None:
    runtime, _engine = await _runtime(tmp_path)
    tenant = f"{TENANT}-approval"
    try:
        provider = ScriptedProvider(
            [
                {"url": "https://example.com/form"},
                {"kind": "click", "node": "Buy now", "text_contains": "Order confirmed"},
                {"kind": "type", "node": "#after", "value": "never"},
            ]
        )
        result = await run_agent_goal(
            runtime,
            tenant,
            "buy the item",
            allowed_domains=["example.com"],
            provider=provider,
            close_on_finish=True,
        )
        assert result["status"] == "awaiting_approval"
        assert result["session_open"] is True
        assert result["result"]["awaiting_approval"]["approval_id"].startswith("ap_")
        assert len(await runtime.list_sessions(tenant)) == 1
    finally:
        await runtime.shutdown()


async def test_blocked_start_url_stops_before_calling_the_model(tmp_path: Path) -> None:
    runtime, _engine = await _runtime(tmp_path)
    tenant = f"{TENANT}-blocked"
    try:
        provider = ScriptedProvider([{"kind": "hover", "node": "#continue"}])
        result = await run_agent_goal(
            runtime,
            tenant,
            "get past the wall",
            url="https://example.com/captcha",
            allowed_domains=["example.com"],
            provider=provider,
            close_on_finish=False,
        )
        assert result["status"] == "blocked"
        assert result["challenge_vendor"]
        assert result["session_open"] is True
        assert result["result"]["decisions"] == 0
        assert provider.calls == 0
    finally:
        await runtime.shutdown()


async def test_env_provider_is_owned_and_closed_but_injected_provider_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _engine = await _runtime(tmp_path)
    tenant = f"{TENANT}-owned"
    closed: list[bool] = []

    class OwnedProvider:
        model = "owned-model"

        async def decide(self, context: DecisionContext) -> Decision | None:
            return None

        async def aclose(self) -> None:
            closed.append(True)

    class InjectedProvider:
        model = "injected-model"

        async def decide(self, context: DecisionContext) -> Decision | None:
            return None

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(agent, "provider_from_env", lambda: OwnedProvider())
    try:
        owned = await run_agent_goal(runtime, tenant, "noop", close_on_finish=True)
        assert owned["status"] == "ok"
        assert owned["llm"] == {"model": "owned-model", "configured": True}
        assert closed == [True]

        injected = await run_agent_goal(
            runtime, tenant, "noop", provider=InjectedProvider(), close_on_finish=True
        )
        assert injected["status"] == "ok"
        assert injected["llm"]["model"] == "injected-model"
        assert closed == [True]  # the caller-owned provider was not closed here

        bad = await run_agent_goal(runtime, tenant, "noop", session_id="bs_lone", provider=InjectedProvider())
        assert bad["status"] == "failed"
        assert "session_id and lease" in bad["error"]
    finally:
        await runtime.shutdown()


async def test_invalid_llm_configuration_is_reported_without_creating_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    monkeypatch.setenv("WEBLENS_LLM_TIMEOUT_S", "not-a-number")

    class ExplodingRuntime:
        async def create_session(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no session should be created for invalid configuration")

    result = await run_agent_goal(ExplodingRuntime(), TENANT, "do it")
    assert result["status"] == "failed"
    assert "invalid LLM configuration" in result["error"]


# ------------------------------------ CLI -----------------------------------


def test_cli_agent_parser_accepts_flags() -> None:
    args = cli._build_parser().parse_args(
        [
            "agent",
            "find a job",
            "--url",
            "https://example.com",
            "--domain",
            "example.com",
            "--domain",
            "jobs.example.com",
            "--max-decisions",
            "4",
            "--review-acknowledged",
            "--pretty",
        ]
    )
    assert args.command == "agent"
    assert args.goal == "find a job"
    assert args.url == "https://example.com"
    assert args.domain == ["example.com", "jobs.example.com"]
    assert args.max_decisions == 4
    assert args.review_acknowledged is True


def test_cli_agent_without_llm_env_exits_2(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("WEBLENS_LLM_BASE_URL", "WEBLENS_LLM_MODEL", "WEBLENS_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["agent", "read example.com"]) == 2
    assert "WEBLENS_LLM_BASE_URL" in capsys.readouterr().err


def test_cli_agent_runs_goal_and_maps_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    captured: dict[str, Any] = {}
    calls: list[dict[str, Any]] = []
    next_payload: dict[str, Any] = {"status": "ok", "result": {"decisions": 1}}

    class FakeRuntime:
        def __init__(self, settings: Any) -> None:
            self.settings = settings
            captured["settings"] = settings
            captured["shutdown"] = False

        async def shutdown(self) -> None:
            captured["shutdown"] = True

    async def fake_run_agent_goal(runtime: Any, tenant: str, goal: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"tenant": tenant, "goal": goal, "kwargs": kwargs})
        return dict(next_payload)

    monkeypatch.setattr("weblens.browser.runtime.BrowserRuntime", FakeRuntime)
    monkeypatch.setattr(agent, "run_agent_goal", fake_run_agent_goal)

    assert cli.main(
        [
            "agent",
            "summarize the page",
            "--url",
            "https://example.com",
            "--domain",
            "example.com",
            "--max-decisions",
            "3",
        ]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert captured["settings"].browser_agent_enabled is True
    assert captured["shutdown"] is True
    assert calls == [
        {
            "tenant": "default",
            "goal": "summarize the page",
            "kwargs": {
                "url": "https://example.com",
                "allowed_domains": ["example.com"],
                "max_decisions": 3,
                "close_on_finish": True,
                "review_acknowledged": False,
            },
        }
    ]

    next_payload = {"status": "blocked", "error": "a bot wall or challenge was detected"}
    assert cli.main(["agent", "get through the wall"]) == 1
    second = capsys.readouterr()
    payload = json.loads(second.out)
    assert payload["status"] == "blocked"
    assert "bot wall" in second.err


def _approval_payload() -> dict[str, Any]:
    return {
        "status": "awaiting_approval",
        "session_id": "bs_1",
        "lease": "ls_1",
        "error": "this decision changes remote state and needs an explicit approval",
        "result": {
            "awaiting_approval": {
                "action_hash": "h1",
                "approval_id": "ap_1",
                "kind": "click",
                "node": "Buy now",
                "expiry": 4_102_444_800.0,
            },
            "steps": [{"dispatched": False, "description": "open the order form"}],
        },
    }


def test_cli_agent_awaiting_approval_without_tty_prints_guidance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    executed: list[dict[str, Any]] = []

    class FakeRuntime:
        def __init__(self, settings: Any) -> None:
            pass

        async def execute_action(self, *args: Any, **kwargs: Any) -> Any:
            executed.append({"args": args, "kwargs": kwargs})

        async def shutdown(self) -> None:
            pass

    async def fake_goal(runtime: Any, tenant: str, goal: str, **kwargs: Any) -> dict[str, Any]:
        return _approval_payload()

    monkeypatch.setattr("weblens.browser.runtime.BrowserRuntime", FakeRuntime)
    monkeypatch.setattr(agent, "run_agent_goal", fake_goal)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    assert cli.main(["agent", "buy the item"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "awaiting_approval"
    assert "human approval" in captured.err
    assert "interactive terminal" in captured.err
    assert "browser_agent_run" in captured.err
    assert executed == []


def test_cli_agent_interactive_approval_executes_exact_ticket_and_resumes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    calls: list[dict[str, Any]] = []
    executed: list[dict[str, Any]] = []
    finished: dict[str, Any] = {"status": "ok", "answer": "ordered", "result": {"decisions": 1, "steps": []}}

    class FakeRuntime:
        def __init__(self, settings: Any) -> None:
            pass

        async def execute_action(self, tenant: str, session_id: str, lease: str, **kwargs: Any) -> Any:
            executed.append({"tenant": tenant, "session_id": session_id, "lease": lease, **kwargs})

        async def shutdown(self) -> None:
            pass

    async def fake_goal(runtime: Any, tenant: str, goal: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return _approval_payload() if len(calls) == 1 else dict(finished)

    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr("weblens.browser.runtime.BrowserRuntime", FakeRuntime)
    monkeypatch.setattr(agent, "run_agent_goal", fake_goal)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", fake_input)

    assert cli.main(["agent", "buy the item", "--domain", "example.com", "--max-decisions", "4"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "ok"
    assert "approval required: click on 'Buy now'" in captured.err
    assert "model reason: open the order form" in captured.err
    assert prompts and "Approve and execute this exact action?" in prompts[0]
    assert executed == [
        {"tenant": "default", "session_id": "bs_1", "lease": "ls_1", "approval_id": "ap_1", "action_hash": "h1"}
    ]
    assert len(calls) == 2
    assert calls[1]["session_id"] == "bs_1"
    assert calls[1]["lease"] == "ls_1"
    assert calls[1]["close_on_finish"] is True
    assert calls[1]["max_decisions"] == 4
    assert "url" not in calls[1]


def test_cli_agent_declined_approval_stops_without_dispatch_and_escapes_terminal_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    executed: list[dict[str, Any]] = []
    payload = _approval_payload()
    payload["result"]["awaiting_approval"]["node"] = "Buy \x1b[31mnow\x1b[0m\nfake line"
    payload["result"]["steps"][0]["description"] = "reason\x1b]0;pwned\x07"

    class FakeRuntime:
        def __init__(self, settings: Any) -> None:
            pass

        async def execute_action(self, *args: Any, **kwargs: Any) -> Any:
            executed.append({"args": args, "kwargs": kwargs})

        async def shutdown(self) -> None:
            pass

    async def fake_goal(runtime: Any, tenant: str, goal: str, **kwargs: Any) -> dict[str, Any]:
        return payload

    monkeypatch.setattr("weblens.browser.runtime.BrowserRuntime", FakeRuntime)
    monkeypatch.setattr(agent, "run_agent_goal", fake_goal)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    assert cli.main(["agent", "buy the item"]) == 1
    captured = capsys.readouterr()
    assert executed == []
    assert "approval declined" in captured.err
    assert "\x1b" not in captured.err
    assert "\x07" not in captured.err
    assert "Buy [31mnow [0m fake line" in captured.err


# ------------------------------------ MCP -----------------------------------


def _names(server: Any) -> set[str]:
    return {t.name for t in server._tool_manager.list_tools()}


async def _call(server: Any, name: str, **arguments: Any) -> dict[str, Any]:
    raw = await server.call_tool(name, arguments)
    content = getattr(raw, "content", None)
    if content:
        first = content[0]
        text = first if isinstance(first, str) else getattr(first, "text", str(first))
    elif isinstance(raw, tuple):
        text = raw[0]
    else:
        text = raw if isinstance(raw, str) else str(raw)
    if not isinstance(text, str):
        text = getattr(text, "text", str(text))
    return json.loads(text)


def test_browser_agent_tool_respects_existing_gates(tmp_path: Path) -> None:
    disabled = Settings(
        browser_agent_enabled=False,
        mcp_profile="full",
        cache_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    server = build_server(WebLens(disabled), profile="full")
    assert "browser_agent_run" not in _names(server)

    enabled = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        mcp_profile="full",
        cache_enabled=False,
        cache_dir=tmp_path / "cache2",
        search_providers="ddg",
    )
    service = WebLens(enabled)
    full = build_server(service, profile="full")
    assert "browser_agent_run" in _names(full)
    core = build_server(WebLens(enabled), profile="core")
    assert "browser_agent_run" not in _names(core)
    refused = build_server(WebLens(enabled), profile="full", allow_stateful=False)
    assert "browser_agent_run" not in _names(refused)


async def test_mcp_agent_tool_reports_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("WEBLENS_LLM_BASE_URL", "WEBLENS_LLM_MODEL", "WEBLENS_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    settings = _settings(tmp_path)
    service = WebLens(settings)
    server = build_server(service, profile="full")
    runtime = service._browser_runtime
    runtime.adapter = FakeBrowserEngine(settings)
    result = await _call(server, "browser_agent_run", goal="read example.com")
    assert result["status"] == "not_configured"
    assert "WEBLENS_LLM_BASE_URL" in result["error"]
    assert await runtime.list_sessions("default") == []


async def test_mcp_agent_tool_runs_loop_with_configured_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBLENS_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("WEBLENS_LLM_MODEL", "qwen2.5:7b")
    settings = _settings(tmp_path)
    service = WebLens(settings)
    server = build_server(service, profile="full")
    runtime = service._browser_runtime
    runtime.adapter = FakeBrowserEngine(settings)
    scripted = ScriptedProvider([{"url": "https://example.com/", "url_contains": "example.com"}])
    monkeypatch.setattr(agent, "provider_from_env", lambda: scripted)

    result = await _call(
        server,
        "browser_agent_run",
        goal="read example",
        url="https://example.com",
        allowed_domains=["example.com"],
        close_on_finish=True,
    )
    assert result["status"] == "ok"
    assert result["created_session"] is True
    assert result["result"]["decisions"] == 1
    assert await runtime.list_sessions("default") == []
