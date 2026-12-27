"""Browser-stack readiness diagnostics for ``weblens doctor``.

This module is deliberately side-effect free apart from creating and removing a
zero-byte probe file in directories the operator already configured. It never
launches Chromium, never opens the journal for writing and never returns secret
values: only booleans, paths and stable reason codes, so ``doctor`` output is
safe to paste into an issue.

The goal is to answer "if I turn the browser on right now, what is missing?"
before an agent discovers it mid-task.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

__all__ = [
    "CHROMIUM_EXECUTABLES",
    "collect_browser_readiness",
    "journal_path_for",
    "playwright_browser_roots",
    "playwright_installed",
    "chromium_available",
    "playwright_version",
]

CHROMIUM_EXECUTABLES = frozenset(
    {
        "chrome",
        "chrome.exe",
        "chromium",
        "chromium.exe",
        "headless_shell",
        "headless_shell.exe",
        "chrome-headless-shell",
        "chrome-headless-shell.exe",
    }
)


def playwright_installed() -> bool:
    return importlib.util.find_spec("playwright") is not None


def playwright_version() -> str | None:
    """Installed Playwright package version, or ``None`` when unavailable."""
    try:
        return importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        return None


def playwright_browser_roots() -> list[Path]:
    """Directories where Playwright keeps downloaded browsers, best-effort."""
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override:
        return [Path(override)]
    if sys.platform.startswith("win"):
        local = os.environ.get("LOCALAPPDATA")
        return [Path(local) / "ms-playwright"] if local else []
    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Caches" / "ms-playwright"]
    return [Path.home() / ".cache" / "ms-playwright"]


def chromium_available(roots: list[Path] | None = None) -> bool:
    """True when a Playwright Chromium build exists where Playwright looks.

    Never launches a browser. ``False`` means "not found", which is what
    ``playwright install chromium`` or ``PLAYWRIGHT_BROWSERS_PATH`` fixes.
    """
    for root in playwright_browser_roots() if roots is None else roots:
        if not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or not child.name.startswith("chromium"):
                continue
            try:
                for candidate in child.rglob("*"):
                    if candidate.is_file() and candidate.name in CHROMIUM_EXECUTABLES:
                        return True
            except OSError:
                continue
    return False


def journal_path_for(settings: Any) -> str:
    """Resolve the journal file path exactly as :class:`BrowserRuntime` does."""
    explicit = str(getattr(settings, "browser_journal_path", "") or "").strip()
    if explicit:
        return explicit
    cache_dir = getattr(settings, "cache_dir", None)
    if cache_dir is None:
        return ""
    return str(Path(cache_dir) / "browser_journal.jsonl")


def _probe_directory(path: Path) -> tuple[bool, str | None]:
    try:
        if not path.exists():
            return False, "directory_missing"
        if not path.is_dir():
            return False, "not_a_directory"
        with tempfile.NamedTemporaryFile(
            dir=path,
            prefix=".weblens-readiness-",
            suffix=".probe",
            delete=True,
        ):
            pass
        return True, None
    except OSError as exc:
        return False, type(exc).__name__


def _probe_journal(journal_path: str) -> tuple[bool, str | None]:
    if not journal_path:
        return False, "path_unresolved"
    target = Path(journal_path)
    if target.exists() and target.is_dir():
        return False, "path_is_directory"
    writable, reason = _probe_directory(target.parent)
    if not writable:
        return False, reason
    if target.exists() and not os.access(target, os.W_OK):
        return False, "file_not_writable"
    return True, None


def collect_browser_readiness(
    settings: Any,
    *,
    playwright_available: bool | None = None,
    chromium_ready: bool | None = None,
    browsers_path: str | None = None,
    temp_dir: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe readiness snapshot for the browser stack.

    ``playwright_available`` and ``chromium_ready`` can be supplied by callers
    (``doctor`` already computes them) or detected here. Detection is
    filesystem-only and performs no network or browser launch.
    """
    enabled = bool(getattr(settings, "browser_agent_enabled", False))
    dashboard_enabled = bool(getattr(settings, "browser_dashboard_enabled", False))
    journal_enabled = bool(getattr(settings, "browser_journal_enabled", False))
    handoff_enabled = bool(getattr(settings, "browser_handoff_enabled", True))
    visible = bool(getattr(settings, "browser_visible", False))
    background_jobs = bool(getattr(settings, "browser_background_jobs", True))
    backend = str(getattr(settings, "browser_backend", "chromium") or "chromium").strip().lower()
    if backend not in {"chromium", "native", "cdp", "devtools"}:
        backend = "chromium"
    evaluate_enabled = bool(getattr(settings, "browser_evaluate_enabled", False))
    cdp_url = str(getattr(settings, "browser_cdp_url", "") or "").strip()
    cdp_error = ""
    if backend == "cdp":
        from .cdp import cdp_endpoint_error

        cdp_error = cdp_endpoint_error(cdp_url)
    browser_executable = ""
    browser_executable_found: bool | None = None
    if backend == "devtools":
        from .devtools import find_browser

        located = find_browser(str(getattr(settings, "browser_executable", "") or ""))
        browser_executable = str(located) if located is not None else ""
        browser_executable_found = located is not None

    has_playwright = playwright_installed() if playwright_available is None else bool(playwright_available)
    has_chromium = chromium_available() if chromium_ready is None else bool(chromium_ready)
    # The native engine needs neither Playwright nor a local Chromium build; the
    # CDP engine needs Playwright (to speak the protocol) but not the local
    # browser download (the browser is whatever the endpoint serves); the
    # devtools engine needs no Playwright at all, only a local Chrome/Chromium/
    # Edge binary that it launches and drives over a stdlib WebSocket.
    needs_playwright = backend in {"chromium", "cdp"}
    needs_chromium = backend == "chromium"
    roots = playwright_browser_roots()
    resolved_browsers_path = (
        browsers_path if browsers_path is not None else (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "")
    )
    resolved_version = version if version is not None else (playwright_version() if has_playwright else None)

    journal_path = journal_path_for(settings)
    resolved_temp = (
        temp_dir
        if temp_dir is not None
        else (str(getattr(settings, "browser_temp_dir", "") or "").strip() or tempfile.gettempdir())
    )
    journal_writable: bool | None = None
    journal_error: str | None = None
    temp_writable: bool | None = None
    temp_error: str | None = None
    if enabled:
        if journal_enabled:
            journal_writable, journal_error = _probe_journal(journal_path)
        temp_writable, temp_error = _probe_directory(Path(resolved_temp))

    auth_configured = bool(getattr(settings, "http_token", None) or getattr(settings, "api_key_map", None))
    if not enabled:
        dashboard_state = "disabled"
        dashboard_reason = "browser_agent_disabled"
    elif not dashboard_enabled:
        dashboard_state = "disabled"
        dashboard_reason = "dashboard_disabled"
    elif not auth_configured:
        dashboard_state = "blocked"
        dashboard_reason = "no_api_key_registry"
    else:
        dashboard_state = "mountable"
        dashboard_reason = "ok"

    issues: list[str] = []
    hints: list[str] = []
    if enabled:
        if needs_playwright and not has_playwright:
            issues.append("playwright_not_installed")
            hints.append("install with: pip install 'ai-native-browser[browser]'")
        if needs_chromium and not has_chromium:
            issues.append("chromium_not_installed")
            hints.append(
                "run: playwright install chromium (or point PLAYWRIGHT_BROWSERS_PATH at an existing browser cache)"
            )
        if backend == "cdp" and cdp_error:
            issues.append("cdp_endpoint_invalid")
            hints.append(f"WEBLENS_BROWSER_CDP_URL: {cdp_error}")
        if backend == "devtools" and not browser_executable_found:
            issues.append("browser_executable_not_found")
            hints.append(
                "install Chrome, Chromium or Edge, or set WEBLENS_BROWSER_EXECUTABLE, or use "
                "browser_backend='chromium' (Playwright) or 'native'"
            )
        if journal_enabled and not journal_writable:
            issues.append("journal_not_writable")
            hints.append(f"journal path {journal_path!r} is not writable ({journal_error or 'unknown'})")
        if not temp_writable:
            issues.append("temp_dir_not_writable")
            hints.append(
                f"temp dir {resolved_temp!r} is not writable ({temp_error or 'unknown'}); "
                "set WEBLENS_BROWSER_TEMP_DIR to a writable directory"
            )
        if dashboard_state == "blocked":
            hints.append("dashboard is enabled but no API key registry exists; set WEBLENS_API_KEYS or --token")

    if not enabled:
        status = "disabled"
    elif issues:
        status = "degraded"
    else:
        status = "ready"

    return {
        "enabled": enabled,
        "status": status,
        "ready": enabled and not issues,
        "issues": issues,
        "hints": hints,
        "playwright": {
            "installed": has_playwright,
            "version": resolved_version,
        },
        "chromium": {
            "available": has_chromium,
            "browsers_path": resolved_browsers_path or None,
            "search_roots": [str(root) for root in roots],
        },
        "paths": {
            "journal_enabled": journal_enabled,
            "journal_path": journal_path or None,
            "journal_writable": journal_writable,
            "journal_error": journal_error,
            "temp_dir": resolved_temp or None,
            "temp_writable": temp_writable,
            "temp_error": temp_error,
        },
        "dashboard": {
            "enabled": dashboard_enabled,
            "state": dashboard_state,
            "mountable": dashboard_state == "mountable",
            "reason": dashboard_reason,
            "auth_configured": auth_configured,
        },
        "handoff": {"enabled": handoff_enabled},
        "engine": {
            "backend": backend,
            "needs_playwright": needs_playwright,
            "needs_chromium": needs_chromium,
            "cdp_url_configured": bool(cdp_url),
            "cdp_url_valid": (not cdp_error) if backend == "cdp" else None,
            "cdp_error": cdp_error or None,
            "browser_executable": browser_executable or None,
            "browser_executable_found": browser_executable_found,
            "evaluate_enabled": evaluate_enabled,
        },
        "visible": visible,
        "background_jobs": background_jobs,
    }
