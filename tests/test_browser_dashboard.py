"""Dashboard auth, CSRF and dispatch tests.

The original dump imported ``fastapi`` and ``weblens.registry``; neither is a
dependency of this project. These tests target the real Starlette dashboard and
the real ``ApiKeyRegistry``.
"""

from __future__ import annotations

import pytest

from weblens.browser.dashboard import create_dashboard, create_test_dashboard
from weblens.config import Settings
from weblens.errors import BrowserSessionClosed
from weblens.tenancy import ApiKeyRegistry

KEY = "test-key-1234"
# Starlette's TestClient sends ``Host: testserver``. That is a legitimate host,
# so it belongs in the allowlist for every request, not just the mutating ones.
BASE = {"X-API-Key": KEY, "Host": "localhost"}
HEADERS = dict(BASE)
MUTATING_HEADERS = {
    "X-API-Key": KEY,
    "X-WebLens-CSRF": "1",
    "Host": "localhost",
    "Origin": "http://localhost",
}


class FakeRuntime:
    """Async stand-in that records calls and returns fixed payloads."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.closed = False
        self.approvals: list[dict] = []

    async def list_sessions(self, tenant: str):
        self.calls.append(("list_sessions", tenant))
        return [{"session_id": "sess1", "lease": "lease1", "epoch": 1}]

    async def list_approvals(self, tenant: str):
        self.calls.append(("list_approvals", tenant))
        return self.approvals

    async def observe(self, tenant: str, session_id: str, lease: str):
        self.calls.append(("observe", tenant, session_id, lease))
        return {
            "url": "https://example.com",
            "title": "Example",
            "text": "Hello",
            "elements": [],
            "document_id": "doc1",
            "generation": 1,
            "dom_hash": "hash1",
            "challenge": False,
            "warnings": [],
        }

    async def execute_action(self, tenant, session_id, lease, approval_id=None, action_hash=None):
        self.calls.append(("execute_action", tenant, session_id, lease, approval_id, action_hash))
        return {"dispatched": True, "verified": True, "semantic_status": "ok"}

    async def screenshot(self, tenant, session_id, lease):
        self.calls.append(("screenshot", tenant, session_id, lease))
        return b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        browser_agent_enabled=True,
        browser_dashboard_enabled=True,
        cache_dir=tmp_path / "cache",
        api_keys=f'{{"test-tenant": "{KEY}"}}',
    )


@pytest.fixture
def registry(settings: Settings) -> ApiKeyRegistry:
    return ApiKeyRegistry(settings.api_key_map)


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime()


@pytest.fixture
def client(settings: Settings, registry: ApiKeyRegistry, runtime: FakeRuntime):
    return create_test_dashboard(settings, registry, runtime=runtime)


# --- index ---------------------------------------------------------------------


def test_dashboard_index_requires_auth(client) -> None:
    assert client.get("/browser").status_code == 401


def test_dashboard_index_with_valid_key(client) -> None:
    response = client.get("/browser", headers=HEADERS)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "WebLens browser" in response.text


def test_dashboard_index_disabled(client, settings: Settings) -> None:
    settings.browser_dashboard_enabled = False
    assert client.get("/browser", headers=HEADERS).status_code == 404


def test_dashboard_index_agent_disabled(client, settings: Settings) -> None:
    settings.browser_agent_enabled = False
    assert client.get("/browser", headers=HEADERS).status_code == 404


# --- mount gate ----------------------------------------------------------------


def _mount(settings: Settings, registry, service) -> bool:
    from starlette.applications import Starlette

    from weblens.cli import _mount_browser_dashboard

    app = Starlette()
    return _mount_browser_dashboard(app, settings, registry, service)


def test_mount_requires_a_key_registry(settings: Settings, capsys) -> None:
    """No registry means no tenant, so there is no dashboard to mount.

    The dashboard derives the tenant from the API key and nothing else. A
    registry-less mount would either reject every request or, worse, fall
    back to a shared identity that every caller can reach.
    """
    from weblens.service import WebLens

    service = WebLens(settings)
    assert _mount(settings, ApiKeyRegistry({}), service) is False
    assert "no API key registry" in capsys.readouterr().err


def test_mount_requires_both_flags(settings: Settings, capsys) -> None:
    from weblens.service import WebLens

    registry = ApiKeyRegistry(settings.api_key_map)

    settings.browser_dashboard_enabled = False
    assert _mount(settings, registry, WebLens(settings)) is False

    settings.browser_dashboard_enabled = True
    settings.browser_agent_enabled = False
    assert _mount(settings, registry, WebLens(settings)) is False


def test_mount_succeeds_with_both_flags_and_a_registry(settings: Settings) -> None:
    from weblens.service import WebLens

    registry = ApiKeyRegistry(settings.api_key_map)
    assert _mount(settings, registry, WebLens(settings)) is True


# --- sessions ------------------------------------------------------------------


def test_list_sessions_requires_auth(client) -> None:
    assert client.get("/browser/api/sessions").status_code == 401


def test_list_sessions_with_valid_key(client, runtime: FakeRuntime) -> None:
    response = client.get("/browser/api/sessions", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == [{"session_id": "sess1", "lease": "lease1", "epoch": 1}]
    assert runtime.calls == [("list_sessions", "test-tenant")]


def test_list_sessions_disabled(client, settings: Settings) -> None:
    settings.browser_agent_enabled = False
    assert client.get("/browser/api/sessions", headers=HEADERS).status_code == 404


def test_list_sessions_accepts_bearer(client, runtime: FakeRuntime) -> None:
    response = client.get(
        "/browser/api/sessions",
        headers={"Authorization": f"Bearer {KEY}", "Host": "localhost"},
    )
    assert response.status_code == 200
    assert runtime.calls[0] == ("list_sessions", "test-tenant")


# --- observe -------------------------------------------------------------------


def test_observe_requires_auth(client) -> None:
    response = client.post("/browser/api/observe", json={"session_id": "sess1", "lease": "lease1"})
    assert response.status_code == 401


def test_observe_valid(client, runtime: FakeRuntime) -> None:
    response = client.post(
        "/browser/api/observe",
        json={"session_id": "sess1", "lease": "lease1"},
        headers=MUTATING_HEADERS,
    )
    assert response.status_code == 200
    assert response.json()["url"] == "https://example.com"
    assert runtime.calls == [("observe", "test-tenant", "sess1", "lease1")]


def test_observe_missing_csrf(client) -> None:
    headers = {"X-API-Key": KEY, "Host": "localhost", "Origin": "http://localhost"}
    response = client.post(
        "/browser/api/observe", json={"session_id": "sess1", "lease": "lease1"}, headers=headers
    )
    assert response.status_code == 403
    assert "CSRF" in response.json()["detail"]


def test_observe_invalid_host(client) -> None:
    headers = {"X-API-Key": KEY, "X-WebLens-CSRF": "1", "Host": "evil.com", "Origin": "http://localhost"}
    response = client.post(
        "/browser/api/observe", json={"session_id": "sess1", "lease": "lease1"}, headers=headers
    )
    assert response.status_code == 403
    assert "Host not allowed" in response.json()["detail"]


def test_observe_invalid_origin(client) -> None:
    headers = {"X-API-Key": KEY, "X-WebLens-CSRF": "1", "Host": "localhost", "Origin": "http://evil.com"}
    response = client.post(
        "/browser/api/observe", json={"session_id": "sess1", "lease": "lease1"}, headers=headers
    )
    assert response.status_code == 403
    assert "Origin not allowed" in response.json()["detail"]


def test_observe_disabled(client, settings: Settings) -> None:
    settings.browser_agent_enabled = False
    response = client.post(
        "/browser/api/observe", json={"session_id": "sess1", "lease": "lease1"}, headers=MUTATING_HEADERS
    )
    assert response.status_code == 404


def test_observe_requires_lease(client) -> None:
    response = client.post("/browser/api/observe", json={"session_id": "sess1"}, headers=MUTATING_HEADERS)
    assert response.status_code == 400


# --- execute -------------------------------------------------------------------


def test_execute_requires_auth(client) -> None:
    response = client.post("/browser/api/execute", json={"session_id": "sess1", "lease": "lease1"})
    assert response.status_code == 401


def test_execute_valid(client, runtime: FakeRuntime) -> None:
    payload = {
        "session_id": "sess1",
        "lease": "lease1",
        "approval_id": "app1",
        "action_hash": "hash1",
    }
    response = client.post("/browser/api/execute", json=payload, headers=MUTATING_HEADERS)
    assert response.status_code == 200
    assert response.json() == {"dispatched": True, "verified": True, "semantic_status": "ok"}
    assert runtime.calls == [("execute_action", "test-tenant", "sess1", "lease1", "app1", "hash1")]


def test_execute_missing_csrf(client) -> None:
    headers = {"X-API-Key": KEY, "Host": "localhost", "Origin": "http://localhost"}
    payload = {"session_id": "sess1", "lease": "lease1", "approval_id": "app1", "action_hash": "hash1"}
    assert client.post("/browser/api/execute", json=payload, headers=headers).status_code == 403


def test_execute_disabled(client, settings: Settings) -> None:
    settings.browser_agent_enabled = False
    payload = {"session_id": "sess1", "lease": "lease1", "approval_id": "app1", "action_hash": "hash1"}
    assert client.post("/browser/api/execute", json=payload, headers=MUTATING_HEADERS).status_code == 404


def test_execute_requires_action_hash(client) -> None:
    payload = {"session_id": "sess1", "lease": "lease1"}
    response = client.post("/browser/api/execute", json=payload, headers=MUTATING_HEADERS)
    assert response.status_code == 400


def test_execute_propagates_session_closed(client, runtime: FakeRuntime, monkeypatch) -> None:
    async def boom(*args, **kwargs):
        raise BrowserSessionClosed("gone", code=None)

    monkeypatch.setattr(runtime, "execute_action", boom)
    payload = {"session_id": "sess1", "lease": "lease1", "action_hash": "hash1"}
    with pytest.raises(BrowserSessionClosed):
        client.post("/browser/api/execute", json=payload, headers=MUTATING_HEADERS)


# --- approvals -----------------------------------------------------------------


def test_approvals_require_auth(client) -> None:
    assert client.get("/browser/api/approvals").status_code == 401


def test_approvals_list_valid(client, runtime: FakeRuntime) -> None:
    runtime.approvals = [
        {
            "session_id": "sess1",
            "approval_id": "ap_1",
            "action_hash": "hash1",
            "kind": "click",
            "node": "Buy now",
            "sensitive": False,
        }
    ]
    response = client.get("/browser/api/approvals", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()[0]["approval_id"] == "ap_1"
    assert runtime.calls == [("list_approvals", "test-tenant")]


def test_approvals_disabled(client, settings: Settings) -> None:
    settings.browser_agent_enabled = False
    assert client.get("/browser/api/approvals", headers=HEADERS).status_code == 404


def test_index_lists_approvals_and_has_execute_control(client) -> None:
    body = client.get("/browser", headers=HEADERS).text
    assert "/browser/api/approvals" in body
    assert "executeApproval" in body
    # The dashboard can only execute an action prepared elsewhere; it has no
    # route that stages one.
    assert "/browser/api/prepare" not in body


# --- screenshot ----------------------------------------------------------------


def test_screenshot_requires_auth(client) -> None:
    response = client.post("/browser/api/screenshot", json={"session_id": "s", "lease": "l"})
    assert response.status_code == 401


def test_screenshot_returns_png(client) -> None:
    response = client.post(
        "/browser/api/screenshot",
        json={"session_id": "sess1", "lease": "lease1"},
        headers=MUTATING_HEADERS,
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def test_screenshot_never_accepts_a_query_token(client, runtime: FakeRuntime) -> None:
    """A lease in the URL lands in logs and history; the old GET route is gone."""
    response = client.get(
        "/browser/api/screenshot/sess1", params={"lease": "lease1"}, headers=HEADERS
    )
    assert response.status_code in {404, 405}
    assert runtime.calls == []


def test_screenshot_requires_csrf(client) -> None:
    response = client.post(
        "/browser/api/screenshot",
        json={"session_id": "sess1", "lease": "lease1"},
        headers={"X-API-Key": KEY, "Host": "localhost"},
    )
    assert response.status_code == 403


def test_screenshot_unsupported(client, monkeypatch, runtime: FakeRuntime) -> None:
    async def none(*args, **kwargs):
        return None

    monkeypatch.setattr(runtime, "screenshot", none)
    response = client.post(
        "/browser/api/screenshot",
        json={"session_id": "sess1", "lease": "lease1"},
        headers=MUTATING_HEADERS,
    )
    assert response.status_code == 501


# --- routing -------------------------------------------------------------------


def test_trailing_slash_serves_index(client) -> None:
    assert client.get("/browser/", headers=HEADERS).status_code == 200


def test_app_is_starlette(settings: Settings, registry: ApiKeyRegistry, runtime: FakeRuntime) -> None:
    from starlette.applications import Starlette

    assert isinstance(create_dashboard(settings, registry, runtime=runtime), Starlette)
