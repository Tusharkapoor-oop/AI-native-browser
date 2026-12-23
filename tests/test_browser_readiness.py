"""Browser-stack readiness diagnostics (`weblens doctor` support)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from weblens.browser import readiness
from weblens.browser.readiness import (
    chromium_available,
    collect_browser_readiness,
    journal_path_for,
    playwright_version,
)
from weblens.config import Settings
from weblens.service import WebLens


def _settings(tmp_path: Path, **overrides: object) -> SimpleNamespace:
    values: dict[str, Any] = {
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": False,
        "browser_journal_enabled": False,
        "browser_journal_path": "",
        "browser_temp_dir": str(tmp_path),
        "browser_visible": False,
        "browser_handoff_enabled": True,
        "browser_background_jobs": True,
        "cache_dir": tmp_path,
        "http_token": None,
        "api_key_map": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_disabled_by_default_reports_disabled_and_no_writes(tmp_path: Path) -> None:
    settings = _settings(tmp_path, browser_agent_enabled=False, browser_journal_enabled=True)
    report = collect_browser_readiness(
        settings,
        playwright_available=False,
        chromium_ready=False,
        temp_dir=str(tmp_path),
    )
    assert report["enabled"] is False
    assert report["status"] == "disabled"
    assert report["ready"] is False
    assert report["issues"] == []
    assert report["paths"]["journal_writable"] is None
    assert report["paths"]["journal_error"] is None
    assert report["paths"]["temp_writable"] is None
    assert report["paths"]["temp_error"] is None
    assert report["dashboard"] == {
        "enabled": False,
        "state": "disabled",
        "mountable": False,
        "reason": "browser_agent_disabled",
        "auth_configured": False,
    }
    assert report["visible"] is False
    assert report["background_jobs"] is True
    assert report["handoff"] == {"enabled": True}


def test_ready_when_dependencies_paths_and_journal_are_usable(tmp_path: Path) -> None:
    journal = tmp_path / "journal.jsonl"
    settings = _settings(
        tmp_path,
        browser_journal_enabled=True,
        browser_journal_path=str(journal),
        api_key_map={"me": "key"},
    )
    report = collect_browser_readiness(
        settings,
        playwright_available=True,
        chromium_ready=True,
        version="1.65.3",
        temp_dir=str(tmp_path),
        browsers_path=r"C:\browsers",
    )
    assert report["status"] == "ready"
    assert report["ready"] is True
    assert report["issues"] == []
    assert report["hints"] == []
    assert report["playwright"] == {"installed": True, "version": "1.65.3"}
    assert report["chromium"] == {
        "available": True,
        "browsers_path": r"C:\browsers",
        "search_roots": [str(root) for root in readiness.playwright_browser_roots()],
    }
    assert report["paths"]["journal_enabled"] is True
    assert report["paths"]["journal_path"] == str(journal)
    assert report["paths"]["journal_writable"] is True
    assert report["paths"]["journal_error"] is None
    assert report["paths"]["temp_writable"] is True
    assert report["dashboard"]["state"] == "disabled"
    assert report["dashboard"]["mountable"] is False
    assert report["dashboard"]["reason"] == "dashboard_disabled"
    assert report["dashboard"]["auth_configured"] is True


def test_missing_dependencies_degrade_with_hints(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    report = collect_browser_readiness(
        settings,
        playwright_available=False,
        chromium_ready=False,
        temp_dir=str(tmp_path),
    )
    assert report["status"] == "degraded"
    assert report["ready"] is False
    assert report["issues"] == ["playwright_not_installed", "chromium_not_installed"]
    assert any("browser" in hint for hint in report["hints"])
    assert any("playwright install chromium" in hint for hint in report["hints"])
    assert report["playwright"]["version"] is None


def test_chromium_missing_only(tmp_path: Path) -> None:
    report = collect_browser_readiness(
        _settings(tmp_path),
        playwright_available=True,
        chromium_ready=False,
        temp_dir=str(tmp_path),
    )
    assert report["issues"] == ["chromium_not_installed"]
    assert report["status"] == "degraded"


def test_journal_path_unwritable_is_reported_without_creating_dirs(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist" / "journal.jsonl"
    settings = _settings(
        tmp_path,
        browser_journal_enabled=True,
        browser_journal_path=str(missing),
    )
    report = collect_browser_readiness(
        settings,
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(tmp_path),
    )
    assert report["status"] == "degraded"
    assert "journal_not_writable" in report["issues"]
    assert report["paths"]["journal_writable"] is False
    assert report["paths"]["journal_error"] == "directory_missing"
    assert not missing.parent.exists()
    assert any("not writable" in hint for hint in report["hints"])


def test_journal_path_pointing_at_directory_is_rejected(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        browser_journal_enabled=True,
        browser_journal_path=str(tmp_path),
    )
    report = collect_browser_readiness(
        settings,
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(tmp_path),
    )
    assert report["paths"]["journal_writable"] is False
    assert report["paths"]["journal_error"] == "path_is_directory"


def test_unwritable_temp_dir_is_reported(tmp_path: Path) -> None:
    missing = tmp_path / "no-temp"
    report = collect_browser_readiness(
        _settings(tmp_path),
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(missing),
    )
    assert report["status"] == "degraded"
    assert "temp_dir_not_writable" in report["issues"]
    assert report["paths"]["temp_writable"] is False
    assert report["paths"]["temp_error"] == "directory_missing"

    file_not_dir = tmp_path / "a-file"
    file_not_dir.write_text("x", encoding="utf-8")
    report2 = collect_browser_readiness(
        _settings(tmp_path),
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(file_not_dir),
    )
    assert report2["paths"]["temp_error"] == "not_a_directory"


def test_temp_dir_defaults_to_system_temp_when_not_configured(tmp_path: Path) -> None:
    settings = _settings(tmp_path, browser_temp_dir="")
    report = collect_browser_readiness(
        settings,
        playwright_available=True,
        chromium_ready=True,
    )
    assert report["paths"]["temp_dir"]
    assert report["paths"]["temp_writable"] is True


def test_dashboard_requires_agent_dashboard_and_registry(tmp_path: Path) -> None:
    token_settings = _settings(tmp_path, browser_dashboard_enabled=True, http_token="tok")
    report = collect_browser_readiness(
        token_settings,
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(tmp_path),
    )
    assert report["dashboard"] == {
        "enabled": True,
        "state": "mountable",
        "mountable": True,
        "reason": "ok",
        "auth_configured": True,
    }
    assert report["status"] == "ready"

    blocked = collect_browser_readiness(
        _settings(tmp_path, browser_dashboard_enabled=True),
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(tmp_path),
    )
    assert blocked["dashboard"]["state"] == "blocked"
    assert blocked["dashboard"]["mountable"] is False
    assert blocked["dashboard"]["reason"] == "no_api_key_registry"
    assert blocked["status"] == "ready"  # dashboard is optional; browser works
    assert any("API key registry" in hint for hint in blocked["hints"])


def test_visible_and_handoff_flags_are_surfaced(tmp_path: Path) -> None:
    report = collect_browser_readiness(
        _settings(tmp_path, browser_visible=True, browser_handoff_enabled=False, browser_background_jobs=False),
        playwright_available=True,
        chromium_ready=True,
        temp_dir=str(tmp_path),
    )
    assert report["visible"] is True
    assert report["handoff"] == {"enabled": False}
    assert report["background_jobs"] is False


def test_journal_path_for_matches_runtime_resolution(tmp_path: Path) -> None:
    assert journal_path_for(_settings(tmp_path)) == str(tmp_path / "browser_journal.jsonl")
    assert journal_path_for(_settings(tmp_path, browser_journal_path="  /tmp/j.jsonl  ")) == "/tmp/j.jsonl"
    assert journal_path_for(SimpleNamespace(browser_journal_path="", cache_dir=None)) == ""


def test_chromium_available_scans_expected_layout(tmp_path: Path) -> None:
    assert chromium_available(roots=[tmp_path / "missing"]) is False
    assert chromium_available(roots=[tmp_path]) is False
    firefox = tmp_path / "firefox-1000"
    firefox.mkdir()
    (firefox / "firefox.exe").write_text("x", encoding="utf-8")
    assert chromium_available(roots=[tmp_path]) is False

    chromium = tmp_path / "chromium-1234"
    nested = chromium / "chrome-win"
    nested.mkdir(parents=True)
    (nested / "not-a-browser.txt").write_text("x", encoding="utf-8")
    assert chromium_available(roots=[tmp_path]) is False
    (nested / "chrome.exe").write_text("x", encoding="utf-8")
    assert chromium_available(roots=[tmp_path]) is True


def test_playwright_browser_roots_honours_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert readiness.playwright_browser_roots() == [tmp_path]
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    roots = readiness.playwright_browser_roots()
    assert isinstance(roots, list)


def test_playwright_version_is_string_or_none() -> None:
    version = playwright_version()
    if readiness.playwright_installed():
        assert isinstance(version, str) and version
    else:
        assert version is None


async def test_doctor_includes_browser_readiness_and_keeps_legacy_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        browser_agent_enabled=True,
        browser_dashboard_enabled=False,
        browser_journal_enabled=True,
        browser_journal_path=str(tmp_path / "journal.jsonl"),
        browser_temp_dir=str(tmp_path),
        browser_handoff_enabled=True,
    )
    monkeypatch.setattr("weblens.service._chromium_executable_available", lambda: True)
    svc = WebLens(settings)
    try:
        info = await svc.doctor()
    finally:
        await svc.close()
    assert info["ok"] is True
    assert info["browser_agent"]["enabled"] is True
    assert info["browser_agent"]["playwright_installed"] is True
    assert info["browser_agent"]["chromium_available"] is True
    assert info["browser_agent"]["handoff_enabled"] is True
    assert "hint" not in info["browser_agent"]
    report = info["browser_readiness"]
    assert report["enabled"] is True
    assert report["playwright"]["version"] == playwright_version()
    assert report["chromium"]["available"] is True
    assert report["paths"]["journal_writable"] is True
    assert report["paths"]["temp_writable"] is True
    assert report["status"] == ("ready" if readiness.playwright_installed() else "degraded")
    assert "lease" not in str(report).lower()
