"""Checks for the packaging and deployment files shipped at the repo root.

These do not build the image or run the installer; they pin the parts that
would silently rot: non-root container, health probe, auth requirement on the
non-loopback bind, loopback-only port publishing, installer safety, and the
MCP registry manifest matching ``pyproject.toml``.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _project() -> dict[str, object]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        data = tomllib.load(handle)
    return data["project"]


def test_container_runs_unprivileged_and_uses_the_owned_engine() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-bookworm" in dockerfile
    assert "chromium" in dockerfile  # distro package, not a Playwright download
    assert "[browser]" not in dockerfile
    assert "playwright install" not in dockerfile.lower()
    assert "WEBLENS_BROWSER_BACKEND=devtools" in dockerfile
    assert "WEBLENS_BROWSER_EXECUTABLE=/usr/bin/chromium" in dockerfile
    assert re.search(r"^USER\s+(?!root\b)\S+", dockerfile, re.MULTILINE)
    assert "HEALTHCHECK" in dockerfile
    assert "http://127.0.0.1:8765/healthz" in dockerfile
    assert 'ENTRYPOINT ["weblens", "serve", "--http", "--host", "0.0.0.0", "--port", "8765"]' in dockerfile


def test_compose_publishes_on_loopback_and_requires_api_keys() -> None:
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "127.0.0.1:8765:8765" in compose
    assert "WEBLENS_API_KEYS" in compose
    assert "${WEBLENS_API_KEYS:?" in compose  # compose refuses to start without a key
    assert "no-new-privileges:true" in compose
    assert "cap_drop:" in compose
    assert "weblens-data:/data" in compose
    # The dashboard stays on loopback; no 0.0.0.0 port mapping.
    assert "0.0.0.0:" not in compose

    yaml = pytest.importorskip("yaml")
    parsed = yaml.safe_load(compose)
    service = parsed["services"]["weblens"]
    assert service["ports"] == ["127.0.0.1:8765:8765"]
    assert "WEBLENS_API_KEYS" in service["environment"]
    assert service["volumes"] == ["weblens-data:/data"]
    assert "weblens-data" in parsed["volumes"]
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]


def test_dockerignore_keeps_secrets_and_caches_out_of_the_context() -> None:
    entries = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    for required in (".git", ".venv", ".env", ".env.*", "__pycache__/", "tests/", "docs/"):
        assert required in entries
    assert "!README.md" in entries


def test_install_sh_is_a_safe_posix_installer() -> None:
    script = (ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    assert script.startswith("#!/bin/sh\n")
    assert "set -eu" in script
    assert "sys.version_info >= (3, 11)" in script
    assert "python3.11" in script
    assert "ai-native-browser" in script
    assert "--skip-browser" in script
    assert "--install-dir" in script
    # Never pipe a download into a shell or silently overwrite an existing venv.
    assert "curl" not in script.replace("curl -fsSL", "")
    assert 'if [ ! -x "$VENV_PY" ]' in script
    assert "venv/bin/weblens" in script


def test_server_json_matches_the_mcp_registry_schema_and_project() -> None:
    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    project = _project()

    assert manifest["$schema"].endswith("/server.schema.json")
    assert re.fullmatch(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+", manifest["name"])
    assert manifest["name"].startswith("io.github.Tusharkapoor-oop/")
    assert 1 <= len(manifest["description"]) <= 100
    assert manifest["version"] == project["version"]
    assert manifest["repository"] == {
        "url": "https://github.com/Tusharkapoor-oop/AI-native-browser",
        "source": "github",
    }

    packages = manifest["packages"]
    assert isinstance(packages, list) and len(packages) == 1
    package = packages[0]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == project["name"]
    assert package["version"] == project["version"]
    assert package["transport"] == {"type": "stdio"}
    for env in package["environmentVariables"]:
        assert env["name"].startswith("WEBLENS_")
        assert env["isRequired"] is False


@pytest.mark.parametrize(
    "relative",
    ["Dockerfile", "compose.yaml", ".dockerignore", "scripts/install.sh", "server.json"],
)
def test_distribution_files_exist_at_the_repository_root(relative: str) -> None:
    assert (ROOT / relative).is_file()
