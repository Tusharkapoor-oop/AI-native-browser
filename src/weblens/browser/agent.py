"""One-call goal runner for the governed browser.

This is the product entry point over :func:`run_decision_loop`: give it a goal
(and optionally a starting URL) and an OpenAI-compatible endpoint configured
through ``WEBLENS_LLM_BASE_URL`` / ``WEBLENS_LLM_MODEL`` /
``WEBLENS_LLM_API_KEY``. The model only proposes each step; every runtime rule
still applies - approval for state-changing actions, post-condition
verification, the per-session allowlist, the egress proxy and the stop on a
detected challenge.

The helper is shared by the ``weblens agent`` CLI command and the
``browser_agent_run`` MCP tool so both paths behave identically.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .decision import run_decision_loop
from .providers import OpenAICompatibleProvider

__all__ = [
    "AgentNotConfigured",
    "provider_environment",
    "provider_from_env",
    "run_agent_goal",
]

_ENV_PREFIX = "WEBLENS_LLM_"
_NOT_CONFIGURED_MESSAGE = (
    "LLM endpoint is not configured: set WEBLENS_LLM_BASE_URL "
    "(for example http://127.0.0.1:11434/v1 for Ollama) and WEBLENS_LLM_MODEL, "
    "optionally WEBLENS_LLM_PROVIDER (openai, ollama, anthropic, gemini, azure, cohere, "
    "openrouter, groq, mistral, local); set WEBLENS_LLM_API_KEY only for hosted endpoints"
)
# Statuses in which the loop deliberately leaves the session open so a person
# or the calling client can continue it (approval ticket, manual takeover or a
# recovery review). Mirrors run_decision_loop's close_session rule.
_PAUSED_STATUSES = frozenset({"awaiting_approval", "awaiting_human", "uncertain", "needs_review"})


class AgentNotConfigured(RuntimeError):
    """Raised when no LLM endpoint is configured for the goal runner."""


def _safe_base_url(value: str) -> str:
    """Return a credential-free and query-free URL for diagnostics.

    A misconfigured base URL must not leak userinfo or a token embedded in a
    query string through ``weblens doctor`` or a JSON result.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def provider_environment() -> dict[str, Any]:
    """Report the LLM provider environment without ever returning the key.

    ``configured`` is true when ``WEBLENS_LLM_BASE_URL`` or
    ``WEBLENS_LLM_MODEL`` is set. A key alone is not an endpoint. ``base_url``
    is reported without userinfo, query or fragment so a token pasted into the
    URL cannot leak through diagnostics.
    """
    base_url = (os.environ.get(_ENV_PREFIX + "BASE_URL") or "").strip()
    model = (os.environ.get(_ENV_PREFIX + "MODEL") or "").strip()
    api_key_set = bool((os.environ.get(_ENV_PREFIX + "API_KEY") or "").strip())
    prompt_format = ((os.environ.get(_ENV_PREFIX + "PROMPT_FORMAT") or "").strip().lower()) or "text"
    provider = (
        (os.environ.get(_ENV_PREFIX + "PROVIDER") or os.environ.get(_ENV_PREFIX + "FORMAT") or "").strip().lower()
    ) or "openai"
    from .providers import PROVIDER_PRESETS, WIRE_FORMATS

    preset = PROVIDER_PRESETS.get(provider)
    wire_format = preset[0] if preset else (provider if provider in WIRE_FORMATS else "openai")
    return {
        "configured": bool(base_url or model),
        "base_url": _safe_base_url(base_url),
        "model": model,
        "api_key_set": api_key_set,
        "prompt_format": prompt_format,
        "provider": provider,
        "wire_format": wire_format,
    }


def provider_from_env() -> OpenAICompatibleProvider:
    """Build the provider from ``WEBLENS_LLM_*`` or raise ``AgentNotConfigured``."""
    if not provider_environment()["configured"]:
        raise AgentNotConfigured(_NOT_CONFIGURED_MESSAGE)
    return OpenAICompatibleProvider.from_env(_ENV_PREFIX)


async def _close_quietly(runtime: Any, tenant: str, session_id: str, lease: str) -> None:
    try:
        await runtime.close(tenant, session_id, lease)
    except Exception:
        pass


def _error_text(exc: BaseException) -> str:
    message = str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {message}"


async def run_agent_goal(
    runtime: Any,
    tenant: str,
    goal: str,
    *,
    url: str | None = None,
    allowed_domains: list[str] | None = None,
    session_id: str | None = None,
    lease: str | None = None,
    max_decisions: int | None = None,
    close_on_finish: bool = False,
    review_acknowledged: bool = False,
    label: str | None = None,
    provider: Any | None = None,
) -> dict[str, Any]:
    """Drive ``goal`` with a configured provider and return a structured result.

    ``provider`` lets tests and callers inject any ``DecisionProvider``; when
    omitted the OpenAI-compatible provider is built from ``WEBLENS_LLM_*`` and
    closed before returning. No session is created when the provider is not
    configured, so a misconfigured call leaves nothing behind.
    """
    clean_goal = str(goal or "").strip()
    if not clean_goal:
        return {"status": "failed", "goal": "", "error": "goal must be a non-empty string"}

    owns_provider = provider is None
    if provider is None:
        try:
            provider = provider_from_env()
        except AgentNotConfigured as exc:
            return {
                "status": "not_configured",
                "goal": clean_goal,
                "error": str(exc),
                "llm": provider_environment(),
            }
        except ValueError as exc:
            return {
                "status": "failed",
                "goal": clean_goal,
                "error": f"invalid LLM configuration: {exc}",
                "llm": provider_environment(),
            }

    if bool(session_id) != bool(lease):
        if owns_provider:
            await _close_provider(provider)
        return {
            "status": "failed",
            "goal": clean_goal,
            "error": "session_id and lease must be provided together",
        }

    created_session = False
    sid = str(session_id or "")
    les = str(lease or "")
    try:
        if not sid:
            try:
                created = await runtime.create_session(
                    tenant,
                    list(allowed_domains or []),
                    label=(label or f"agent: {clean_goal}")[:120],
                )
            except Exception as exc:
                return {
                    "status": "failed",
                    "goal": clean_goal,
                    "error": _error_text(exc),
                    "session_id": None,
                    "lease": None,
                    "created_session": False,
                }
            sid = str(created.get("session_id") or "")
            les = str(created.get("lease") or "")
            created_session = True

        if url:
            try:
                observation = await runtime.navigate(tenant, sid, les, str(url))
            except Exception as exc:
                if created_session and close_on_finish:
                    await _close_quietly(runtime, tenant, sid, les)
                return {
                    "status": "failed",
                    "goal": clean_goal,
                    "error": _error_text(exc),
                    "session_id": sid,
                    "lease": les,
                    "created_session": created_session,
                    "session_open": not (created_session and close_on_finish),
                    "start_url": str(url),
                }
            if getattr(observation, "challenge", False):
                vendor = getattr(observation, "challenge_vendor", "") or ""
                if created_session and close_on_finish:
                    await _close_quietly(runtime, tenant, sid, les)
                return {
                    "status": "blocked",
                    "goal": clean_goal,
                    "error": "a bot wall or challenge was detected; the model was not invoked",
                    "session_id": sid,
                    "lease": les,
                    "created_session": created_session,
                    "session_open": not (created_session and close_on_finish),
                    "start_url": str(url),
                    "challenge_vendor": vendor,
                    "result": {
                        "status": "blocked",
                        "goal": clean_goal,
                        "decisions": 0,
                        "steps": [],
                        "final_url": getattr(observation, "url", ""),
                        "final_title": getattr(observation, "title", ""),
                        "challenge_vendor": vendor,
                    },
                }

        try:
            summary = await run_decision_loop(
                runtime,
                tenant,
                sid,
                les,
                clean_goal,
                provider,
                max_decisions=max_decisions,
                close_on_finish=close_on_finish,
                review_acknowledged=review_acknowledged,
            )
        except Exception as exc:
            if created_session and close_on_finish:
                await _close_quietly(runtime, tenant, sid, les)
            return {
                "status": "failed",
                "goal": clean_goal,
                "error": _error_text(exc),
                "session_id": sid,
                "lease": les,
                "created_session": created_session,
            }
    finally:
        if owns_provider:
            await _close_provider(provider)

    status = str(summary.get("status") or "failed")
    payload: dict[str, Any] = {
        "status": status,
        "goal": clean_goal,
        "answer": str(summary.get("answer") or ""),
        "session_id": sid,
        "lease": les,
        "created_session": created_session,
        "session_open": not (close_on_finish and status not in _PAUSED_STATUSES),
        "llm": {"model": str(getattr(provider, "model", "") or ""), "configured": True},
        "result": summary,
    }
    if url:
        payload["start_url"] = str(url)
    return payload


async def _close_provider(provider: Any) -> None:
    aclose = getattr(provider, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:
            pass
