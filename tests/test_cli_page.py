"""Tests for the one-shot ``weblens page`` command."""

from __future__ import annotations

import base64
import json

import pytest

from weblens import cli
from weblens.browser import runtime as runtime_module
from weblens.browser.engine import FakeBrowserEngine
from weblens.browser.runtime import BrowserRuntime

DOC_HTML = """<!doctype html>
<html><head><title>Example article</title>
<meta name="description" content="A short description">
</head><body>
<h1>Main heading</h1>
<a href="/next">Next page</a>
<p>Some readable body text.</p>
<table><tr><th>Name</th><th>Price</th></tr><tr><td>Widget</td><td>9</td></tr></table>
</body></html>
"""


class DocEngine(FakeBrowserEngine):
    """Fake engine that fills a document so views and evaluate are testable."""

    async def navigate(self, page, url: str) -> None:  # type: ignore[override]
        await super().navigate(page, url)
        page.html = DOC_HTML
        page.title = "Example article"
        page.text = "Main heading Some readable body text."


@pytest.fixture
def page_env(monkeypatch):
    """Point the CLI at a fake engine and a clean, browser-enabled environment."""
    for name in (
        "WEBLENS_BROWSER_BACKEND",
        "WEBLENS_BROWSER_CDP_URL",
        "WEBLENS_BROWSER_EVALUATE_ENABLED",
        "WEBLENS_ALLOW_BROWSER",
        "WEBLENS_BROWSER_AGENT_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WEBLENS_ALLOW_BROWSER", "true")
    monkeypatch.setenv("WEBLENS_BROWSER_AGENT_ENABLED", "true")
    monkeypatch.setenv("WEBLENS_CACHE_ENABLED", "false")

    created: list[BrowserRuntime] = []

    def factory(settings):
        instance = BrowserRuntime(settings, adapter=DocEngine(settings))
        created.append(instance)
        return instance

    monkeypatch.setattr(runtime_module, "BrowserRuntime", factory)
    return created


def _run(capsys, argv: list[str]) -> tuple[int, dict, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else {}
    return code, payload, captured.err


def test_page_parser_defaults() -> None:
    args = cli._build_parser().parse_args(["page", "https://example.com"])
    assert args.command == "page"
    assert args.view == "text"
    assert args.backend is None
    assert args.expression is None
    parsed = cli._build_parser().parse_args(
        ["page", "https://example.com", "--view", "tables", "--backend", "native", "--domain", "example.com"]
    )
    assert parsed.view == "tables"
    assert parsed.backend == "native"
    assert parsed.domain == ["example.com"]
    owned = cli._build_parser().parse_args(["page", "https://example.com", "--backend", "devtools"])
    assert owned.backend == "devtools"


def test_page_text_view(page_env, capsys) -> None:
    code, payload, err = _run(capsys, ["page", "https://example.com/article"])
    assert code == 0, err
    assert payload["status"] == "ok"
    assert payload["url"] == "https://example.com/article"
    assert payload["title"] == "Example article"
    assert payload["view"] == "text"
    assert payload["rendered"] is True
    assert "readable body text" in payload["text"]
    assert payload["challenge"] is False


@pytest.mark.parametrize(
    ("view", "check"),
    [
        ("html", lambda doc: doc["html"].startswith("<!doctype")),
        ("links", lambda doc: doc["links"][0]["href"] == "https://example.com/next"),
        ("markdown", lambda doc: doc["markdown"].startswith("# Main heading")),
        ("metadata", lambda doc: doc["title"] == "Example article"),
        ("tables", lambda doc: doc["tables"][0]["headers"] == ["Name", "Price"]),
        ("forms", lambda doc: doc["forms"] == []),
        ("tree", lambda doc: doc["headings"][0]["text"] == "Main heading"),
        ("structured-data", lambda doc: doc["items"] == []),
        ("cookies", lambda doc: doc["values_redacted"] is True),
    ],
)
def test_page_document_views(page_env, capsys, view: str, check) -> None:
    code, payload, err = _run(capsys, ["page", "https://example.com/article", "--view", view])
    assert code == 0, err
    assert payload["view"] == view
    assert check(payload["document"])


def test_page_markdown_options_and_table_csv(page_env, capsys) -> None:
    code, payload, err = _run(
        capsys,
        [
            "page",
            "https://example.com/article",
            "--view",
            "markdown",
            "--selector",
            "body",
            "--main-only",
            "--no-links",
            "--no-images",
        ],
    )
    assert code == 0, err
    doc = payload["document"]
    assert "[Next page]" not in doc["markdown"]
    assert "Next page" in doc["markdown"]
    assert doc["main_only"] is True
    assert doc["selector"] == "body"

    parsed = cli._build_parser().parse_args(
        ["page", "https://example.com", "--view", "tables", "--table-format", "csv"]
    )
    assert parsed.table_format == "csv"

    code, payload, err = _run(
        capsys, ["page", "https://example.com/article", "--view", "tables", "--table-format", "csv"]
    )
    assert code == 0, err
    assert payload["document"]["format"] == "csv"
    assert payload["document"]["csv"].startswith("Name,Price\r\nWidget,9\r\n")


def test_page_observe_view(page_env, capsys) -> None:
    code, payload, err = _run(capsys, ["page", "https://example.com/article", "--view", "observe"])
    assert code == 0, err
    assert payload["elements"] == []
    assert payload["generation"] >= 1


def test_page_eval_requires_setting(page_env, capsys) -> None:
    code, payload, err = _run(capsys, ["page", "https://example.com/article", "--eval", "1+1"])
    assert code == 2
    assert payload == {}
    assert "WEBLENS_BROWSER_EVALUATE_ENABLED" in err


def test_page_eval_flag_is_the_approval(page_env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("WEBLENS_BROWSER_EVALUATE_ENABLED", "true")
    code, payload, err = _run(capsys, ["page", "https://example.com/article", "--eval", "1+1"])
    assert code == 0, err
    assert payload["eval"]["kind"] == "evaluate"
    assert payload["eval"]["eval_result"] == {"expression": "1+1", "value": None}


def test_page_challenge_is_reported_not_solved(page_env, capsys, monkeypatch) -> None:
    async def wall(self, page, url: str) -> None:  # type: ignore[override]
        await FakeBrowserEngine.navigate(self, page, url)
        page.title = "Just a moment..."
        page.text = "Checking your browser before accessing. Verify you are human."
        page.challenge = True

    monkeypatch.setattr(DocEngine, "navigate", wall)
    code, payload, err = _run(capsys, ["page", "https://example.com/wall"])
    assert code == 1
    assert payload["status"] == "blocked"
    assert payload["challenge"] is True
    assert "never solves" in payload["detail"]


def test_page_refuses_when_browsing_disabled(page_env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("WEBLENS_ALLOW_BROWSER", "false")
    code, payload, err = _run(capsys, ["page", "https://example.com/"])
    assert code == 2
    assert payload == {}
    assert "browsing is disabled" in err


def test_page_reports_unsupported_screenshot_and_pdf(page_env, capsys) -> None:
    code, payload, err = _run(
        capsys, ["page", "https://example.com/article", "--screenshot", "out.png", "--pdf", "out.pdf"]
    )
    assert code == 0, err
    assert payload["screenshot"] == {"status": "unsupported"}
    assert payload["pdf"] == {"status": "unsupported"}
    assert any("screenshot unsupported" in warning for warning in payload["warnings"])


def test_page_saves_screenshot_when_engine_has_renderer(page_env, capsys, tmp_path, monkeypatch) -> None:
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )

    async def shot(self, tenant, session_id, lease):
        return png

    monkeypatch.setattr(BrowserRuntime, "screenshot", shot)
    target = tmp_path / "shot.png"
    code, payload, err = _run(capsys, ["page", "https://example.com/article", "--screenshot", str(target)])
    assert code == 0, err
    assert target.read_bytes() == png
    assert payload["screenshot"]["bytes"] == len(png)
    assert payload["screenshot"]["status"] == "ok"
