"""Tests for the built-in skill catalog, its CLI and its MCP prompts."""

from __future__ import annotations

import json
import types
from typing import Any

import pytest

from weblens import cli, skills
from weblens.config import Settings
from weblens.mcp_server import build_server
from weblens.service import WebLens

REQUIRED_BROWSER_SKILLS = {
    "browser_browse_and_read",
    "browser_scroll_long_page",
    "browser_fill_form",
    "browser_apply_to_job",
    "browser_email_triage",
    "browser_email_reply",
    "browser_login_handoff",
    "browser_handle_challenge",
    "browser_checkout",
    "browser_background_goal",
    "browser_agent_goal",
    "browser_supervised_operator",
    "browser_compare_pages",
}
REQUIRED_RESEARCH_SKILLS = {"web_research", "source_comparison", "site_crawl_and_answer"}


def test_catalog_is_complete_and_names_are_unique() -> None:
    names = [skill.name for skill in skills.SKILLS]
    assert len(names) == len(set(names))
    assert len(skills.SKILLS) >= 15
    assert set(names) >= REQUIRED_BROWSER_SKILLS
    assert set(names) >= REQUIRED_RESEARCH_SKILLS
    for skill in skills.SKILLS:
        assert skill.title and skill.description and skill.when
        assert skill.tools and skill.steps
        assert skill.category in {"browser", "research"}
        assert skill.guardrails, skill.name


def test_browser_skills_carry_safety_guardrails() -> None:
    for skill in skills.list_skills("browser"):
        joined = " ".join(skill.guardrails)
        assert "CAPTCHA" in joined, skill.name
        assert "approval" in joined.lower(), skill.name
        assert "untrusted data" in joined, skill.name
    for skill in skills.list_skills("research"):
        assert any("untrusted" in rule for rule in skill.guardrails), skill.name


def test_scroll_skill_teaches_pixels_and_observe_loop() -> None:
    skill = skills.skill_by_name("browser_scroll_long_page")
    assert skill is not None
    text = skills.render_skill(skill)
    assert "kind='scroll'" in text
    assert "800" in text
    assert "browser_observe" in text
    assert "-800" in text
    assert "CAPTCHA" in text


def test_extract_skill_teaches_declarative_schema_and_one_call_helpers() -> None:
    skill = skills.skill_by_name("browser_extract_structured_data")
    assert skill is not None
    text = skills.render_skill(skill)
    assert "browser_extract" in skill.tools
    assert "browser_find" in skill.tools and "browser_wait" in skill.tools
    assert "browser_act" in skill.tools
    assert "container" in text and "multiple" in text
    assert '"selector"' in text and '"type": "number"' in text
    assert "[REDACTED]" in text and "blocked" in text
    assert "CAPTCHA" in text


def test_browse_skill_teaches_pagination_and_find() -> None:
    skill = skills.skill_by_name("browser_browse_and_read")
    assert skill is not None
    text = skills.render_skill(skill)
    assert "browser_find" in skill.tools
    assert "next_offset" in text and "text_truncated" in text
    assert "browser_observe(offset=0, limit=4000)" in text


def test_render_skill_includes_workflow_tools_and_example() -> None:
    skill = skills.skill_by_name("browser_apply_to_job")
    assert skill is not None
    text = skills.render_skill(skill)
    assert text.startswith("# Skill: Complete a job application")
    assert "Workflow:" in text and "Guardrails:" in text
    assert "browser_goal_run" in text
    assert "Example request:" in text
    assert text.endswith("\n")


def test_skill_by_name_missing_and_catalog_json() -> None:
    assert skills.skill_by_name("nope") is None
    assert skills.skill_by_name("") is None
    payload = skills.skill_catalog("browser")
    assert payload["status"] == "ok"
    assert payload["count"] == len(skills.list_skills("browser")) >= len(REQUIRED_BROWSER_SKILLS)
    assert payload["skills"][0]["category"] == "browser"
    assert "guardrails" in payload["skills"][0]
    json.dumps(payload)
    rendered_research = skills.render_skills("research")
    assert rendered_research.count("# Skill:") == len(skills.list_skills("research"))
    assert len(skills.list_skills("research")) >= len(REQUIRED_RESEARCH_SKILLS)
    assert "local_llm_quickstart" in rendered_research


def _skills_args(**overrides: Any) -> types.SimpleNamespace:
    base: dict[str, Any] = {"name": None, "category": None, "as_json": False, "pretty": False}
    base.update(overrides)
    return types.SimpleNamespace(**base)


def test_cli_skills_lists_and_filters(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli._run_skills_command(_skills_args()) == 0
    out = capsys.readouterr().out
    assert "browser_scroll_long_page" in out and "web_research" in out
    assert "[browser]" in out and "[research]" in out

    assert cli._run_skills_command(_skills_args(category="browser")) == 0
    out = capsys.readouterr().out
    assert "browser_scroll_long_page" in out
    assert "web_research" not in out


def test_cli_skills_prints_one_skill_as_text_or_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli._run_skills_command(_skills_args(name="browser_email_reply")) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Skill: Draft and send a webmail reply")
    assert "browser_action_prepare" in out

    assert cli._run_skills_command(_skills_args(name="browser_email_reply", as_json=True, pretty=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["name"] == "browser_email_reply"
    assert payload["category"] == "browser"


def test_cli_skills_json_catalog(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli._run_skills_command(_skills_args(as_json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == len(skills.SKILLS)
    assert payload["status"] == "ok"


def test_cli_skills_unknown_name_and_empty_category(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli._run_skills_command(_skills_args(name="not-a-skill")) == 2
    err = capsys.readouterr().err
    assert "unknown skill 'not-a-skill'" in err
    assert "browser_scroll_long_page" in err

    assert cli._run_skills_command(_skills_args(category="other")) == 2
    assert "no skills in category 'other'" in capsys.readouterr().err


def test_main_dispatches_skills_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["skills", "--category", "research"]) == 0
    assert "web_research" in capsys.readouterr().out


def _prompt_names(server: Any) -> set[str]:
    prompts = server._prompt_manager.list_prompts()
    return {prompt.name for prompt in prompts}


def test_browser_skill_prompts_only_when_browser_surface_exists(tmp_path) -> None:
    disabled = Settings(cache_dir=tmp_path / "cache", search_providers="ddg")
    core = build_server(WebLens(disabled), profile="core")
    assert _prompt_names(core) >= REQUIRED_RESEARCH_SKILLS
    assert not (REQUIRED_BROWSER_SKILLS & _prompt_names(core))

    enabled = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        cache_dir=tmp_path / "cache2",
        search_providers="ddg",
    )
    full = build_server(WebLens(enabled), profile="full")
    assert _prompt_names(full) >= REQUIRED_BROWSER_SKILLS

    refused = build_server(WebLens(enabled), profile="full", allow_stateful=False)
    assert not (REQUIRED_BROWSER_SKILLS & _prompt_names(refused))
    assert _prompt_names(refused) >= REQUIRED_RESEARCH_SKILLS


async def test_skill_prompt_returns_playbook(tmp_path) -> None:
    settings = Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        cache_dir=tmp_path / "cache",
        search_providers="ddg",
    )
    server = build_server(WebLens(settings), profile="full")
    result = await server.get_prompt("browser_scroll_long_page")
    text = "\n".join(
        getattr(message.content, "text", str(message.content))
        for message in result.messages
    )
    assert "browser_action_prepare" in text
    assert "kind='scroll'" in text
    assert "CAPTCHA" in text

    core = build_server(WebLens(Settings(cache_dir=tmp_path / "cache2", search_providers="ddg")), profile="core")
    research = await core.get_prompt("web_research")
    research_text = "\n".join(
        getattr(message.content, "text", str(message.content))
        for message in research.messages
    )
    assert "web_search" in research_text
    assert "exact character span" in research_text
