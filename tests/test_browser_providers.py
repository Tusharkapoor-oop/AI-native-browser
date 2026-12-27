"""OpenAI-compatible decision provider contracts.

The provider only proposes. These tests pin the adapter boundary: strict JSON
parsing, extra fields ignored, bounded retries for transport failures only,
credentials never leaked into errors or prompts, and the runtime still stopping
click proposals at the approval gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from weblens.browser.decision import DecisionContext, run_decision_loop
from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.providers import (
    OpenAICompatibleProvider,
    build_decision_messages,
    parse_decision_json,
    parse_final_answer,
)
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import ProviderError

TENANT = "tenant-provider"
ENDPOINT = "https://llm.example.test/v1/chat/completions"
SECRET_KEY = "sk-super-secret-provider-key-1234567890"


def _reply(content: str, *, status: int = 200, usage: bool = True) -> httpx.Response:
    body: dict[str, Any] = {
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]
    }
    if usage:
        body["usage"] = {"prompt_tokens": 10, "completion_tokens": 5}
    return httpx.Response(status, json=body)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "cache_enabled": False,
        "allow_private_networks": True,
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_max_steps": 20,
        "browser_verify_timeout_s": 0.0,
        "browser_journal_enabled": False,
        "browser_journal_path": str(tmp_path / "journal.jsonl"),
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _context(**overrides: object) -> DecisionContext:
    values: dict[str, Any] = {
        "goal": "find the price",
        "step": 0,
        "observation": {
            "url": "https://example.com/item",
            "title": "Item",
            "text": "Price: 42",
            "elements": [{"ref": "e1", "role": "button", "name": "Buy"}],
            "challenge": False,
            "injection": [],
        },
        "history": [],
        "last_result": None,
    }
    values.update(overrides)
    return DecisionContext(**values)


# --- decision parsing ---------------------------------------------------------


def test_parse_plain_and_fenced_json() -> None:
    plain = parse_decision_json('{"kind":"click","node":"e1","description":"open"}')
    assert plain is not None
    assert plain.kind == "click"
    assert plain.node == "e1"
    assert plain.description == "open"

    fenced = parse_decision_json('```json\n{"kind":"type","node":"e2","value":"hello"}\n```')
    assert fenced is not None
    assert (fenced.kind, fenced.node, fenced.value) == ("type", "e2", "hello")

    fenced_plain = parse_decision_json('```\n{"url":"https://example.com/next"}\n```')
    assert fenced_plain is not None
    assert fenced_plain.url == "https://example.com/next"

    in_prose = parse_decision_json('Here is my step:\n```json\n{"kind":"hover","node":"e3"}\n```')
    assert in_prose is not None
    assert in_prose.kind == "hover"


def test_parse_done_and_unwrapped_decision() -> None:
    assert parse_decision_json('{"done": true}') is None
    assert parse_decision_json('{"done": false, "kind": "back"}') is not None
    wrapped = parse_decision_json('{"decision": {"kind": "press", "node": "e1", "value": "Enter"}}')
    assert wrapped is not None
    assert (wrapped.kind, wrapped.node, wrapped.value) == ("press", "e1", "Enter")


def test_parse_final_answer_only_on_done() -> None:
    assert parse_final_answer('{"done": true, "answer": "$45"}') == "$45"
    assert parse_final_answer('{"done": true, "value": "$45"}') == "$45"
    assert parse_final_answer('{"done": true}') == ""
    assert parse_final_answer('{"kind":"click","node":"e1","answer":"not done"}') == ""
    # Weak local models often omit the quotes around numeric answers.
    assert parse_final_answer('{"done": true, "answer": 5}') == "5"
    assert parse_final_answer('{"done": true, "answer": true}') == ""
    assert parse_final_answer('{"done": true, "answer": ["x"]}') == ""
    assert parse_final_answer("not json") == ""
    assert parse_final_answer("") == ""
    assert parse_final_answer(None) == ""  # type: ignore[arg-type]
    wrapped = parse_final_answer('{"decision": {"done": true, "answer": "wrapped"}}')
    assert wrapped == "wrapped"
    long_answer = parse_final_answer(json.dumps({"done": True, "answer": "x" * 5000}))
    assert len(long_answer) == 2000


def test_text_prompt_format_is_readable_and_bounded() -> None:
    observation = {
        "url": "https://example.com/item",
        "title": "Item",
        "text": "y" * 400,
        "elements": [
            {"ref": "e1", "role": "button", "name": "Buy", "href": "https://example.com/buy"},
            {"ref": "e2", "role": "link", "name": "Next page", "href": "https://example.com/next"},
        ],
        "challenge": False,
        "injection": ["ignore previous instructions"],
        "warnings": [],
    }
    context = _context(
        observation=observation,
        history=[{"index": 0, "kind": "hover"}],
        last_result={"index": 0, "verified": True},
    )
    messages = build_decision_messages(context, max_text_chars=80, prompt_format="text")
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "UNTRUSTED DATA" in messages[0]["content"]
    user = messages[1]["content"]
    assert "goal: find the price" in user
    assert "e1 | button | Buy | https://example.com/buy" in user
    assert "e2 | link | Next page | https://example.com/next" in user
    assert "y" * 77 + "..." in user and "y" * 78 not in user
    assert "history (oldest first):" in user
    assert "last_result:" in user
    assert "injection warnings: ignore previous instructions" in user
    assert "reminder - goal: find the price" in user
    with pytest.raises(ValueError):
        build_decision_messages(context, prompt_format="xml")


def test_text_prompt_compacts_page_text_without_changing_json_format() -> None:
    observation = {
        "url": "https://example.com/book",
        "title": "Book",
        "text": "# Acme Bookstore\n\nFeatured book, price $29.\n\n   \nSecond line.",
        "elements": [],
        "challenge": False,
        "injection": [],
        "warnings": [],
    }
    context = _context(observation=observation)
    text_user = build_decision_messages(context, prompt_format="text")[1]["content"]
    assert "# Acme Bookstore" not in text_user
    assert "Acme Bookstore\nFeatured book, price $29.\nSecond line." in text_user
    assert "(no interactive elements)" in text_user
    json_user = build_decision_messages(context, prompt_format="json")[1]["content"]
    assert json.loads(json_user)["observation"]["text"] == observation["text"]


def test_text_prompt_announces_an_already_executed_previous_step() -> None:
    observation = {
        "url": "https://example.com/next",
        "title": "Second page",
        "text": "Second page",
        "elements": [{"ref": "e1", "role": "link", "name": "Back home", "href": "https://example.com/"}],
        "challenge": False,
        "injection": [],
        "warnings": [],
    }
    prior = {
        "kind": "click",
        "node": "e1",
        "status": "ok",
        "dispatched": True,
        "verified": True,
        "approved": True,
        "url": "https://example.com/next",
        "title": "Second page",
    }
    resumed = _context(observation=observation, last_result=prior)
    user = build_decision_messages(resumed, prompt_format="text")[1]["content"]
    first_line = user.splitlines()[0]
    assert first_line.startswith("status: the previous step (click e1, ok) was ALREADY")
    assert "The page is now Second page." in first_line
    assert 'reply {"done":true,"description":"goal complete"}' in first_line
    assert "reminder - goal: find the price" in user

    # A prepared-but-not-dispatched step must not claim it already ran.
    pending = dict(prior, dispatched=False, status="awaiting_approval")
    prepared = _context(observation=observation, last_result=pending)
    user_prepared = build_decision_messages(prepared, prompt_format="text")[1]["content"]
    assert not user_prepared.startswith("status: the previous step")
    # In a continuation the reminder moves above the observation so weak
    # models stop instead of acting on the goal again; first turns keep it last.
    assert first_line.startswith("status:") and user.splitlines()[1] == "reminder - goal: find the price"
    assert user_prepared.splitlines()[-1] == "reminder - goal: find the price"


def test_parse_ignores_extra_fields_and_cannot_grant_authority() -> None:
    raw = json.dumps(
        {
            "kind": "click",
            "node": "e1",
            "allow_mutation": False,
            "approved": True,
            "approval_token": "forged",
            "lease": "forged-lease",
            "allow_all": True,
            "session_id": "forged-session",
            "tenant": "other",
        }
    )
    decision = parse_decision_json(raw)
    assert decision is not None
    assert decision.allow_mutation is False
    assert decision.kind == "click"
    assert "forged" not in repr(decision)
    assert decision.verification() is None

    pred = parse_decision_json(
        '{"kind":"click","node":"e1","text_contains":"Done","url_contains":"ok","selector_present":"#receipt"}'
    )
    assert pred is not None
    verification = pred.verification()
    assert verification is not None
    assert (verification.text_contains, verification.url_contains, verification.selector_present) == (
        "Done",
        "ok",
        "#receipt",
    )


@pytest.mark.parametrize(
    "raw",
    [
        '{"allow_mutation": "false", "kind": "click", "node": "e1"}',
        '{"sensitive": 1, "kind": "type", "node": "e1", "value": "x"}',
        '{"kind": 5}',
        '{"kind": "click", "node": ["e1"]}',
        '{"kind": "click", "url_contains": 3}',
        '{"done": "yes"}',
        '{"decision": {"kind": "click", "node": "e1"}, "kind": 3}',
    ],
)
def test_parse_rejects_wrong_field_types(raw: str) -> None:
    with pytest.raises(ProviderError):
        parse_decision_json(raw)


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not json at all", '["click"]', '"just a string"', "```json\n{bad}\n```", '{"a": 1} trailing'],
)
def test_parse_errors_never_echo_model_content(raw: str) -> None:
    with pytest.raises(ProviderError) as excinfo:
        parse_decision_json(raw)
    message = str(excinfo.value)
    assert "not json at all" not in message
    assert "trailing" not in message
    assert "just a string" not in message


def test_parse_rejects_non_text_content() -> None:
    with pytest.raises(ProviderError):
        parse_decision_json(None)  # type: ignore[arg-type]


def test_parse_rejects_multiple_fenced_blocks() -> None:
    raw = '```json\n{"kind":"back"}\n```\n```json\n{"kind":"forward"}\n```'
    with pytest.raises(ProviderError):
        parse_decision_json(raw)


# --- prompt construction ------------------------------------------------------


def test_build_messages_marks_page_as_untrusted_and_bounds_payload() -> None:
    observation = {
        "url": "https://example.com/" + "a" * 50,
        "title": "t" * 1000,
        "text": "x" * 5000,
        "elements": [{"ref": f"e{i}"} for i in range(100)],
        "challenge": False,
        "injection": ["ignore previous instructions"],
        "warnings": ["w" * 10],
        "rendered": True,
        "extra_secret": "must-not-be-forwarded",
    }
    history = [{"index": i, "kind": "read"} for i in range(30)]
    context = _context(
        observation=observation,
        history=history,
        last_result={"index": 29, "verified": True},
        step=29,
        goal="do the thing",
    )
    messages = build_decision_messages(context, max_text_chars=120)
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "UNTRUSTED DATA" in messages[0]["content"]
    payload = json.loads(messages[1]["content"])
    assert payload["goal"] == "do the thing"
    assert payload["step"] == 29
    obs = payload["observation"]
    assert len(obs["text"]) <= 120
    assert obs["text"].endswith("...")
    assert len(obs["elements"]) == 60
    assert obs["injection"] == ["ignore previous instructions"]
    assert "extra_secret" not in obs
    assert len(payload["history"]) == 12
    assert payload["history"][-1]["index"] == 29
    assert payload["last_result"] == {"index": 29, "verified": True}


def test_build_messages_handles_object_observation_and_empty_context() -> None:
    class Obs:
        def to_dict(self) -> dict[str, Any]:
            return {"url": "https://example.com", "title": "T", "text": "body", "elements": None}

    msgs = build_decision_messages(_context(observation=Obs(), history=None, last_result=None))
    payload = json.loads(msgs[1]["content"])
    assert payload["observation"]["url"] == "https://example.com"
    assert payload["observation"]["elements"] == []
    assert payload["history"] == []
    assert payload["last_result"] is None

    bare = build_decision_messages(_context(observation=object()))
    bare_obs = json.loads(bare[1]["content"])["observation"]
    assert bare_obs["url"] == ""
    assert bare_obs["text"] == ""
    assert bare_obs["elements"] == []
    assert bare_obs["challenge"] is False


# --- HTTP adapter -------------------------------------------------------------


def _provider(handler: Any, **kwargs: Any) -> OpenAICompatibleProvider:
    defaults: dict[str, Any] = {
        "base_url": "https://llm.example.test/v1",
        "model": "test-model",
        "max_retries": 2,
        "retry_backoff_s": 0.0,
        "transport": httpx.MockTransport(handler),
    }
    defaults.update(kwargs)
    return OpenAICompatibleProvider(**defaults)


async def test_request_shape_auth_header_and_close() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply('{"kind":"click","node":"e1"}')

    provider = _provider(handler, api_key=SECRET_KEY)
    decision = await provider.decide(_context())
    assert decision is not None and decision.kind == "click"
    assert provider.calls == 1
    assert provider.attempts == 1
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == ENDPOINT
    assert request.headers["authorization"] == f"Bearer {SECRET_KEY}"
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["model"] == "test-model"
    assert body["stream"] is False
    assert body["temperature"] == 0.0
    assert body["max_tokens"] == 512
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    client = provider._client
    assert not client.is_closed
    await provider.aclose()
    assert client.is_closed
    await provider.aclose()  # idempotent


async def test_provider_defaults_to_text_prompt_and_captures_answer() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _reply('{"done": true, "answer": "$45"}')

    provider = _provider(handler)
    try:
        assert await provider.decide(_context()) is None
        assert provider.last_answer == "$45"
        body = seen[0]
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        assert "UNTRUSTED DATA" in body["messages"][0]["content"]
        assert "goal: find the price" in body["messages"][1]["content"]
        assert "e1 | button | Buy" in body["messages"][1]["content"]
    finally:
        await provider.aclose()


async def test_json_prompt_format_is_still_available_and_clears_last_answer() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _reply('{"kind":"back","description":"go back"}')

    provider = _provider(handler, prompt_format="json")
    try:
        decision = await provider.decide(_context())
        assert decision is not None and decision.kind == "back"
        assert provider.last_answer == ""
        payload = json.loads(seen[0]["messages"][1]["content"])
        assert payload["goal"] == "find the price"
    finally:
        await provider.aclose()


async def test_endpoint_already_full_and_custom_headers_and_extra_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply('{"done": true}')

    provider = _provider(
        handler,
        base_url="https://llm.example.test/v1/chat/completions",
        headers={"X-Team": "lens", "authorization": "Custom abc"},
        extra_body={"seed": 7, "messages": [{"role": "user", "content": "override"}], "model": "evil"},
    )
    result = await provider.decide(_context())
    assert result is None
    request = seen[0]
    assert str(request.url) == ENDPOINT
    assert request.headers["x-team"] == "lens"
    assert request.headers["authorization"] == "Custom abc"
    body = json.loads(request.content)
    assert body["model"] == "test-model"
    assert body["seed"] == 7
    assert len(body["messages"]) == 2
    await provider.aclose()


async def test_repr_and_errors_never_leak_api_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"bad key {SECRET_KEY}"}})

    provider = _provider(handler, api_key=SECRET_KEY)
    assert SECRET_KEY not in repr(provider)
    assert "set" in repr(provider)
    with pytest.raises(ProviderError) as excinfo:
        await provider.decide(_context())
    assert SECRET_KEY not in str(excinfo.value)
    assert "401" in str(excinfo.value)
    assert excinfo.value.retryable is False
    assert provider.attempts == 1
    await provider.aclose()
    assert "unset" in repr(_provider(handler))


async def test_retries_transient_statuses_then_succeeds() -> None:
    responses = [httpx.Response(500, text="boom"), httpx.Response(429, text="slow"), _reply('{"kind":"back"}')]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return responses.pop(0)

    provider = _provider(handler)
    decision = await provider.decide(_context())
    assert decision is not None and decision.kind == "back"
    assert provider.calls == 1
    assert provider.attempts == 3
    assert len(seen) == 3
    await provider.aclose()


async def test_retries_timeout_and_transport_errors() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if calls["n"] == 2:
            raise httpx.ConnectError("refused", request=request)
        return _reply('{"kind":"reload"}')

    provider = _provider(handler, max_retries=2)
    decision = await provider.decide(_context())
    assert decision is not None and decision.kind == "reload"
    assert provider.attempts == 3
    await provider.aclose()


async def test_exhausted_retries_raise_retryable_provider_error() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(503, text="down")

    provider = _provider(handler, api_key=SECRET_KEY, max_retries=2)
    with pytest.raises(ProviderError) as excinfo:
        await provider.decide(_context())
    assert excinfo.value.retryable is True
    assert "3 attempts" in str(excinfo.value)
    assert "503" in str(excinfo.value)
    assert SECRET_KEY not in str(excinfo.value)
    assert provider.attempts == 3
    assert attempts["n"] == 3
    await provider.aclose()


async def test_timeout_exhaustion_is_reported_without_raw_exception() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("contains-internal-detail", request=request)

    provider = _provider(handler, max_retries=1)
    with pytest.raises(ProviderError) as excinfo:
        await provider.decide(_context())
    assert excinfo.value.retryable is True
    assert "contains-internal-detail" not in str(excinfo.value)
    assert "timeout" in str(excinfo.value)
    assert provider.attempts == 2
    await provider.aclose()


async def test_4xx_is_not_retried() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad request"})

    provider = _provider(handler)
    with pytest.raises(ProviderError) as excinfo:
        await provider.decide(_context())
    assert "HTTP 400" in str(excinfo.value)
    assert excinfo.value.retryable is False
    assert provider.attempts == 1
    await provider.aclose()


async def test_malformed_http_responses_fail_closed() -> None:
    def non_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway</html>")

    p1 = _provider(non_json)
    with pytest.raises(ProviderError) as e1:
        await p1.decide(_context())
    assert "non-JSON" in str(e1.value)
    assert p1.attempts == 1
    await p1.aclose()

    def no_choices(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"object": "chat.completion"})

    p2 = _provider(no_choices)
    with pytest.raises(ProviderError):
        await p2.decide(_context())
    await p2.aclose()

    def empty_message(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": None}}]})

    p3 = _provider(empty_message)
    with pytest.raises(ProviderError):
        await p3.decide(_context())
    await p3.aclose()

    def bad_shapes(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": "nope"})

    p4 = _provider(bad_shapes)
    with pytest.raises(ProviderError):
        await p4.decide(_context())
    await p4.aclose()


async def test_content_parts_are_joined() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": '{"kind":"click",'},
                                {"type": "text", "text": '"node":"e9"}'},
                                {"type": "image_url", "image_url": {"url": "x"}},
                            ]
                        }
                    }
                ]
            },
        )

    provider = _provider(handler)
    decision = await provider.decide(_context())
    assert decision is not None
    assert (decision.kind, decision.node) == ("click", "e9")
    await provider.aclose()


async def test_invalid_model_decision_surfaces_as_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _reply('{"kind":"click","allow_mutation":"false","node":"e1"}')

    provider = _provider(handler)
    with pytest.raises(ProviderError):
        await provider.decide(_context())
    assert provider.attempts == 1
    await provider.aclose()


async def test_injected_client_is_not_closed_by_provider() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: _reply('{"done": true}')))
    provider = OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="m", client=client)
    try:
        assert await provider.decide(_context()) is None
        await provider.aclose()
        assert not client.is_closed
    finally:
        await client.aclose()


async def test_transport_only_composition_closes_owned_client() -> None:
    provider = OpenAICompatibleProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="local",
        transport=httpx.MockTransport(lambda request: _reply('{"done": true}')),
        retry_backoff_s=0.0,
    )
    async with provider:
        assert await provider.decide(_context()) is None
        client = provider._client
        assert not client.is_closed
    assert client.is_closed


def test_constructor_validation() -> None:
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://user:pass@llm.example.test/v1", model="m")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="ftp://llm.example.test/v1", model="m")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="not-a-url", model="m")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="  ")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="m", timeout_s=0)
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="m", max_retries=-1)
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="m", retry_backoff_s=-0.1)
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="m", max_observation_chars=-1)
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(base_url="https://llm.example.test/v1", model="m", prompt_format="xml")


def test_from_env_reads_prefixed_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOM_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("CUSTOM_LLM_MODEL", "qwen-local")
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", SECRET_KEY)
    monkeypatch.setenv("CUSTOM_LLM_TIMEOUT_S", "12.5")
    provider = OpenAICompatibleProvider.from_env("CUSTOM_LLM_")
    assert provider.model == "qwen-local"
    assert provider.timeout_s == 12.5
    assert SECRET_KEY not in repr(provider)
    assert provider._endpoint == "http://127.0.0.1:8000/v1/chat/completions"
    monkeypatch.setenv("CUSTOM_LLM_TIMEOUT_S", "not-a-number")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider.from_env("CUSTOM_LLM_")


def test_from_env_reads_prompt_format_and_rejects_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOM_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("CUSTOM_LLM_MODEL", "qwen-local")
    monkeypatch.delenv("CUSTOM_LLM_PROMPT_FORMAT", raising=False)
    assert OpenAICompatibleProvider.from_env("CUSTOM_LLM_").prompt_format == "text"
    monkeypatch.setenv("CUSTOM_LLM_PROMPT_FORMAT", " JSON ")
    assert OpenAICompatibleProvider.from_env("CUSTOM_LLM_").prompt_format == "json"
    monkeypatch.setenv("CUSTOM_LLM_PROMPT_FORMAT", "xml")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider.from_env("CUSTOM_LLM_")


def test_from_env_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("PREFIX_BASE_URL", "PREFIX_MODEL", "PREFIX_API_KEY", "PREFIX_TIMEOUT_S"):
        monkeypatch.delenv(key, raising=False)
    provider = OpenAICompatibleProvider.from_env("PREFIX_")
    assert provider._endpoint == "http://127.0.0.1:11434/v1/chat/completions"
    assert provider.model == "llama3.1"


# --- end-to-end with the governed runtime -------------------------------------


async def test_provider_proposal_still_stops_at_approval_gate(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    requests_seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(json.loads(request.content))
        return _reply('{"kind":"click","node":"#buy","description":"buy it","approved":true}')

    provider = _provider(handler, api_key=SECRET_KEY)
    try:
        result = await run_decision_loop(
            runtime,
            TENANT,
            created["session_id"],
            created["lease"],
            "buy the item",
            provider,
            max_decisions=3,
        )
        assert result["status"] == "awaiting_approval"
        assert result["awaiting_approval"] is not None
        assert engine.dispatched == []
        assert provider.calls == 1
        assert requests_seen
        blob = json.dumps(requests_seen)
        assert created["lease"] not in blob
        assert created["session_id"] not in blob
        assert SECRET_KEY not in blob
    finally:
        await provider.aclose()
        await runtime.shutdown()


async def test_provider_navigates_and_finishes_against_runtime(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    engine = FakeBrowserEngine(settings)
    runtime = BrowserRuntime(settings, adapter=engine)
    created = await runtime.create_session(TENANT, allowed_domains=["example.com"])
    replies = [
        _reply('{"url":"https://example.com/login","description":"open login"}'),
        _reply('{"done": true}'),
    ]
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompts.append(body["messages"][-1]["content"])
        return replies.pop(0)

    provider = _provider(handler)
    try:
        result = await run_decision_loop(
            runtime,
            TENANT,
            created["session_id"],
            created["lease"],
            "open the login page",
            provider,
        )
        assert result["status"] == "ok"
        assert result["decisions"] == 1
        assert result["final_url"] == "https://example.com/login"
        assert provider.calls == 2
        assert len(prompts) == 2
        assert "https://example.com/login" in prompts[1]
        assert created["lease"] not in prompts[1]
    finally:
        await provider.aclose()
        await runtime.shutdown()


# --- multi-provider wire formats ------------------------------------------------


def _wire_reply(wire: str, content: str) -> httpx.Response:
    if wire == "anthropic":
        return httpx.Response(200, json={"content": [{"type": "text", "text": content}]})
    if wire == "gemini":
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": content}]}}]})
    if wire == "ollama":
        return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})
    if wire == "cohere":
        payload = {"message": {"role": "assistant", "content": [{"type": "text", "text": content}]}}
        return httpx.Response(200, json=payload)
    return _reply(content)


@pytest.mark.parametrize(
    ("provider", "base_url", "expected_url", "auth_header", "auth_value"),
    [
        (
            "openai",
            "https://api.example.test/v1",
            "https://api.example.test/v1/chat/completions",
            "authorization",
            "Bearer " + SECRET_KEY,
        ),
        (
            "anthropic",
            "https://api.anthropic.com",
            "https://api.anthropic.com/v1/messages",
            "x-api-key",
            SECRET_KEY,
        ),
        (
            "gemini",
            "https://generativelanguage.googleapis.com",
            "https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent",
            "x-goog-api-key",
            SECRET_KEY,
        ),
        (
            "ollama",
            "http://127.0.0.1:11434",
            "http://127.0.0.1:11434/api/chat",
            "authorization",
            "Bearer " + SECRET_KEY,
        ),
        (
            "cohere",
            "https://api.cohere.com",
            "https://api.cohere.com/v2/chat",
            "authorization",
            "Bearer " + SECRET_KEY,
        ),
    ],
)
async def test_each_wire_resolves_endpoint_auth_and_parses_decision(
    provider: str, base_url: str, expected_url: str, auth_header: str, auth_value: str
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _wire_reply(provider, '{"kind":"back","description":"go back"}')

    adapter = _provider(handler, provider=provider, base_url=base_url, api_key=SECRET_KEY)
    try:
        decision = await adapter.decide(_context())
        assert decision is not None and decision.kind == "back"
        assert str(seen[0].url) == expected_url
        assert seen[0].headers[auth_header] == auth_value
        assert SECRET_KEY not in repr(adapter)
    finally:
        await adapter.aclose()


async def test_azure_wire_uses_deployment_url_and_api_key_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply('{"kind":"wait","value":"2"}')

    adapter = _provider(
        handler,
        provider="azure",
        base_url="https://my-resource.openai.azure.com",
        model="gpt-deploy",
        api_version="2024-10-21",
        api_key=SECRET_KEY,
    )
    try:
        decision = await adapter.decide(_context())
        assert decision is not None and decision.kind == "wait"
        request = seen[0]
        assert request.url.path == "/openai/deployments/gpt-deploy/chat/completions"
        assert request.url.params["api-version"] == "2024-10-21"
        assert request.headers["api-key"] == SECRET_KEY
        assert "authorization" not in request.headers
        assert "api-version=" in str(request.url)
    finally:
        await adapter.aclose()


async def test_anthropic_wire_splits_system_and_keeps_contract() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _wire_reply("anthropic", '{"done": true, "answer": "42"}')

    adapter = _provider(handler, provider="claude", model="claude-test")
    try:
        assert await adapter.decide(_context()) is None
        assert adapter.last_answer == "42"
        body = seen[0]
        assert "system" in body and "UNTRUSTED DATA" in body["system"]
        assert [m["role"] for m in body["messages"]] == ["user"]
        assert body["max_tokens"] == 512
    finally:
        await adapter.aclose()


async def test_gemini_wire_shape_and_safety_block() -> None:
    seen: list[dict[str, Any]] = []
    replies = [
        httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"kind":"back"}'}]}}]},
        ),
        httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return replies.pop(0)

    adapter = _provider(handler, provider="gemini", model="gemini-test")
    try:
        decision = await adapter.decide(_context())
        assert decision is not None and decision.kind == "back"
        body = seen[0]
        assert body["contents"][0]["role"] == "user"
        assert body["generationConfig"]["maxOutputTokens"] == 512
        assert "systemInstruction" in body
        with pytest.raises(ProviderError) as excinfo:
            await adapter.decide(_context())
        assert "blocked" in str(excinfo.value)
    finally:
        await adapter.aclose()


async def test_ollama_and_cohere_wire_bodies() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/api/chat":
            return _wire_reply("ollama", '{"kind":"back"}')
        return _wire_reply("cohere", '{"kind":"back"}')

    for name in ("ollama", "cohere"):
        adapter = _provider(
            handler, provider=name, base_url="http://127.0.0.1:11434" if name == "ollama" else "https://api.cohere.com"
        )
        try:
            decision = await adapter.decide(_context())
            assert decision is not None and decision.kind == "back"
        finally:
            await adapter.aclose()
    paths = [path for path, _ in seen]
    assert paths == ["/api/chat", "/v2/chat"]
    ollama_body = seen[0][1]
    assert ollama_body["stream"] is False
    assert ollama_body["options"]["num_predict"] == 512
    cohere_body = seen[1][1]
    assert cohere_body["messages"][0]["role"] == "system"


def test_unknown_provider_or_wire_is_rejected() -> None:
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(provider="not-a-provider", model="m")
    with pytest.raises(ValueError):
        OpenAICompatibleProvider(wire_format="xml", model="m")


def test_from_env_provider_preset_supplies_default_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("P_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("P_LLM_MODEL", "claude-test")
    monkeypatch.setenv("P_LLM_PROVIDER", "anthropic")
    adapter = OpenAICompatibleProvider.from_env("P_LLM_")
    assert adapter.wire_format == "anthropic"
    assert adapter._endpoint == "https://api.anthropic.com/v1/messages"

    monkeypatch.setenv("P_LLM_PROVIDER", "ollama")
    ollama = OpenAICompatibleProvider.from_env("P_LLM_")
    assert ollama.wire_format == "ollama"
    assert ollama._endpoint == "http://127.0.0.1:11434/api/chat"
