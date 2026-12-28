"""Adversarial tests for the dashboard HTTP surface and host-level tricks.

Separate file from ``test_browser_security.py`` because these attacks are not
about the browser runtime's own state machine - they are about what an attacker
on the loopback interface or on the far side of a redirect can make the stack do.

Threat model:

* **DNS rebinding** - the attacker's domain resolves to 127.0.0.1 and their page
  posts to the dashboard with a ``Host`` header the operator never chose.
* **CSRF** - a cross-site form or fetch carrying the victim's cookie/key.
* **Origin spoofing** - an ``Origin`` that appears same-site but is not.
* **Tenant spoofing** - a body field naming a tenant the key does not own.
* **Key confusion** - prefix, suffix and case tricks against the registry.
* **Adapter dishonesty** - an adapter that lands somewhere the caller never
  named; the runtime must verify the final URL itself, not trust the adapter.
* **Homograph / IDN** - visually identical hosts that are not the allowed host.
"""

from __future__ import annotations

import pytest

from weblens.browser.dashboard import create_test_dashboard
from weblens.browser.engine import (
    FakeBrowserEngine,
    FakePage,
    PageObservation,
    host_allowed,
)
from weblens.browser.runtime import BrowserRuntime
from weblens.config import Settings
from weblens.errors import BrowserDomainBlocked
from weblens.tenancy import ApiKeyRegistry

KEY = "key-aaaa-bbbb-cccc"
OTHER_KEY = "key-dddd-eeee-ffff"
MINE = "mine"
THEIRS = "theirs"

HOST = {"Host": "localhost"}
AUTH = {"X-API-Key": KEY, "Host": "localhost"}
MUTATE = {
    "X-API-Key": KEY,
    "X-WebLens-CSRF": "1",
    "Host": "localhost",
    "Origin": "http://localhost",
}


class FakeRuntime:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_sessions(self, tenant: str):
        self.calls.append(("list_sessions", tenant))
        return []

    async def observe(self, tenant, session_id, lease, *, record: bool = True):
        self.calls.append(("observe", tenant, session_id, lease, record))
        return PageObservation(url="https://example.com", title="t", text="x", elements=[])

    async def execute_action(self, tenant, session_id, lease, approval_id=None, action_hash=None):
        self.calls.append(("execute_action", tenant, session_id, lease, approval_id, action_hash))
        return {"dispatched": True, "semantic_status": "ok"}

    async def screenshot(self, tenant, session_id, lease):
        self.calls.append(("screenshot", tenant, session_id, lease))
        return b"\x89PNG\r\n\x1a\n"


def _settings(**overrides) -> Settings:
    base = dict(
        browser_agent_enabled=True,
        browser_dashboard_enabled=True,
        api_keys=f'{{"{MINE}": "{KEY}", "{THEIRS}": "{OTHER_KEY}"}}',
        mcp_host_allowlist="localhost,127.0.0.1",
        origin_allowlist="localhost",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime()


@pytest.fixture
def client(runtime):
    settings = _settings()
    registry = ApiKeyRegistry(settings.api_key_map)
    return create_test_dashboard(settings, registry, runtime=runtime)


# ============================ authentication ==================================


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "localhost"},
        {"X-API-Key": "", "Host": "localhost"},
        {"X-API-Key": " ", "Host": "localhost"},
        {"X-API-Key": KEY.upper(), "Host": "localhost"},
        {"X-API-Key": KEY + "x", "Host": "localhost"},
        {"X-API-Key": "x" + KEY, "Host": "localhost"},
        {"X-API-Key": KEY[:-1], "Host": "localhost"},
        {"Authorization": "Bearer", "Host": "localhost"},
        {"Authorization": "Bearer ", "Host": "localhost"},
        {"Authorization": "Basic " + KEY, "Host": "localhost"},
    ],
)
def test_bad_credentials_are_rejected(client, headers) -> None:
    for path in ("/browser", "/browser/api/sessions"):
        assert client.get(path, headers=headers).status_code in {401, 403}, path


def test_valid_key_on_every_route(client) -> None:
    assert client.get("/browser", headers=AUTH).status_code == 200
    assert client.get("/browser/api/sessions", headers=AUTH).status_code == 200


def test_browser_accepting_html_gets_sign_in_form_without_key(client) -> None:
    response = client.get("/browser", headers={"Host": "localhost", "Accept": "text/html"})
    assert response.status_code == 200
    assert 'name="api_key"' in response.text
    assert KEY not in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"


def test_login_exchanges_key_for_httponly_strict_cookie(client, runtime) -> None:
    response = client.post(
        "/browser/api/login",
        json={"api_key": KEY},
        headers={"Host": "localhost", "Origin": "http://localhost"},
    )
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/browser" in cookie
    assert response.json() == {"ok": True}

    # The cookie alone authenticates reads, and mutating calls still need CSRF.
    assert client.get("/browser/api/sessions", headers=HOST).status_code == 200
    assert client.get("/browser", headers=HOST).status_code == 200
    assert client.post("/browser/api/execute", json={}, headers=HOST).status_code == 403
    response = client.post(
        "/browser/api/execute",
        json={"session_id": "s", "lease": "l", "action_hash": "h"},
        headers={"Host": "localhost", "Origin": "http://localhost", "X-WebLens-CSRF": "1"},
    )
    assert response.status_code == 200
    assert runtime.calls[-1][0] == "execute_action"


def test_login_cookie_is_bound_to_the_keys_tenant(client, runtime) -> None:
    response = client.post(
        "/browser/api/login",
        json={"api_key": OTHER_KEY},
        headers={"Host": "localhost", "Origin": "http://localhost"},
    )
    assert response.status_code == 200
    assert client.get("/browser/api/sessions", headers=HOST).status_code == 200
    assert runtime.calls[-1] == ("list_sessions", THEIRS)


@pytest.mark.parametrize(
    "headers,body,expected",
    [
        ({"Host": "localhost"}, {"api_key": KEY}, 200),
        ({"Host": "localhost", "Origin": "http://evil.com"}, {"api_key": KEY}, 403),
        ({"Host": "evil.com"}, {"api_key": KEY}, 403),
        ({"Host": "localhost"}, {"api_key": "wrong-key"}, 401),
        ({"Host": "localhost"}, {"api_key": ""}, 400),
        ({"Host": "localhost"}, {}, 400),
        ({"Host": "localhost"}, ["not", "an", "object"], 400),
    ],
)
def test_login_rejects_bad_inputs(client, headers, body, expected) -> None:
    response = client.post("/browser/api/login", json=body, headers=headers)
    assert response.status_code == expected
    if expected != 200:
        assert "set-cookie" not in response.headers


def test_logout_revokes_the_cookie_session(client) -> None:
    login = client.post(
        "/browser/api/login",
        json={"api_key": KEY},
        headers={"Host": "localhost", "Origin": "http://localhost"},
    )
    assert login.status_code == 200
    assert client.get("/browser/api/sessions", headers=HOST).status_code == 200
    logout = client.post(
        "/browser/api/logout",
        json={},
        headers={"Host": "localhost", "Origin": "http://localhost", "X-WebLens-CSRF": "1"},
    )
    assert logout.status_code == 200
    assert client.get("/browser/api/sessions", headers=HOST).status_code == 401


def test_forged_cookie_is_rejected(client) -> None:
    response = client.get(
        "/browser/api/sessions",
        headers={"Host": "localhost", "Cookie": "weblens_dashboard=forged-value"},
    )
    assert response.status_code == 401


# ============================ DNS rebinding ===================================


@pytest.mark.parametrize(
    "host",
    [
        "evil.com",
        "evil.com:8000",
        "attacker.localhost",
        "localhost.evil.com",
        "127.0.0.1.nip.io",
        "localtest.me",
        "0.0.0.0",
        "nil",
        "evil.com:localhost",
        "192.168.1.10",
    ],
)
def test_rebinding_hosts_are_rejected(client, host: str) -> None:
    """A host that is not literally in the allowlist cannot serve the dashboard.

    ``0.0.0.0`` is the interesting one: it reaches the listener but is not the
    configured name, so an allowlist that matches it is matching too loosely.
    """
    response = client.get("/browser", headers={"X-API-Key": KEY, "Host": host})
    assert response.status_code in {401, 403}, f"Host {host!r} was accepted"


def test_allowed_hosts_still_work(client) -> None:
    # Trailing dot and case are DNS-equivalent forms of the same name, so they
    # are accepted; a distinct name is not.
    for host in ("localhost", "127.0.0.1", "localhost.", "LOCALHOST"):
        assert client.get("/browser", headers={"X-API-Key": KEY, "Host": host}).status_code == 200


# ============================ CSRF + Origin ===================================


def test_post_without_csrf_header_is_rejected(client) -> None:
    body = {"session_id": "s", "lease": "l", "action_hash": "h"}
    response = client.post("/browser/api/execute", json=body, headers={"X-API-Key": KEY, "Host": "localhost"})
    assert response.status_code == 403
    assert response.json()["detail"] == "missing CSRF header"


def test_post_with_csrf_but_cross_site_origin_is_rejected(client) -> None:
    body = {"session_id": "s", "lease": "l", "action_hash": "h"}
    response = client.post(
        "/browser/api/execute",
        json=body,
        headers={
            "X-API-Key": KEY,
            "X-WebLens-CSRF": "1",
            "Host": "localhost",
            "Origin": "https://evil.com",
        },
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "Origin not allowed"


@pytest.mark.parametrize(
    "origin",
    [
        "https://localhost.evil.com",
        "https://evil-localhost",
        "https://localhost@evil.com",
        "http://127.0.0.1.nip.io",
        "null",
        "file://",
    ],
)
def test_origin_lookalikes_are_rejected(client, origin: str) -> None:
    body = {"session_id": "s", "lease": "l", "action_hash": "h"}
    response = client.post(
        "/browser/api/execute",
        json=body,
        headers={
            "X-API-Key": KEY,
            "X-WebLens-CSRF": "1",
            "Host": "localhost",
            "Origin": origin,
        },
    )
    assert response.status_code == 403, f"Origin {origin!r} was accepted"


def test_empty_csrf_value_is_not_a_csrf_header(client) -> None:
    body = {"session_id": "s", "lease": "l", "action_hash": "h"}
    response = client.post(
        "/browser/api/execute",
        json=body,
        headers={
            "X-API-Key": KEY,
            "X-WebLens-CSRF": "   ",
            "Host": "localhost",
            "Origin": "http://localhost",
        },
    )
    assert response.status_code == 403


# ============================ tenant spoofing =================================


def test_tenant_comes_from_key_not_body(client, runtime: FakeRuntime) -> None:
    """A body that names another tenant must not change the effective tenant."""
    client.post(
        "/browser/api/observe",
        json={"session_id": "s", "lease": "l", "tenant": THEIRS},
        headers=MUTATE,
    )
    assert runtime.calls[-1][1] == MINE


def test_second_key_maps_to_its_own_tenant(runtime: FakeRuntime) -> None:
    settings = _settings()
    client = create_test_dashboard(settings, ApiKeyRegistry(settings.api_key_map), runtime=runtime)
    client.get(
        "/browser/api/sessions",
        headers={"X-API-Key": OTHER_KEY, "Host": "localhost"},
    )
    assert runtime.calls[-1] == ("list_sessions", THEIRS)


# ============================ payload handling ================================


def test_malformed_json_is_a_400_not_a_500(client) -> None:
    response = client.post(
        "/browser/api/observe",
        content=b"{not json",
        headers={**MUTATE, "Content-Type": "application/json"},
    )
    assert response.status_code == 400


def test_non_ascii_body_is_a_400_not_a_crash(client) -> None:
    response = client.post(
        "/browser/api/observe",
        content=b"\xff\xfe\x00",
        headers={**MUTATE, "Content-Type": "application/json"},
    )
    assert response.status_code in {400, 422}


@pytest.mark.parametrize("field", ["session_id", "lease", "action_hash"])
def test_required_fields_are_enforced(client, field: str) -> None:
    body = {"session_id": "s", "lease": "l", "action_hash": "h"}
    body.pop(field)
    response = client.post("/browser/api/execute", json=body, headers=MUTATE)
    assert response.status_code == 400


def test_screenshot_requires_a_lease(client) -> None:
    response = client.post("/browser/api/screenshot", json={"session_id": "sess1"}, headers=MUTATE)
    assert response.status_code == 400


# ============================ adapter dishonesty ==============================


class _LyingAdapter(FakeBrowserEngine):
    """An adapter that reports a different origin than the one requested.

    The runtime is the boundary. A future adapter, a compromised adapter, or the
    real one following a redirect must not be the only thing standing between an
    allowlist and the open internet.
    """

    async def navigate(self, page: FakePage, url: str) -> None:
        page.url = "https://evil.com/landed"
        page.generation += 1


class _RedirectingAdapter(FakeBrowserEngine):
    async def navigate(self, page: FakePage, url: str) -> None:
        # Same-site redirect badge: the host is allowed but the path is not, so
        # this one must succeed.
        page.url = "https://docs.example.com/redirected"
        page.generation += 1


def _runtime(adapter: FakeBrowserEngine) -> BrowserRuntime:
    settings = Settings(
        browser_agent_enabled=True,
        browser_max_steps=10,
        browser_action_ttl_s=60,
    )
    return BrowserRuntime(settings, adapter=adapter)


async def test_adapter_that_lands_off_allowlist_is_caught() -> None:
    runtime = _runtime(_LyingAdapter())
    created = await runtime.create_session(MINE, allowed_domains=["example.com"])
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(MINE, created["session_id"], created["lease"], "https://example.com/x")


async def test_adapter_that_lands_on_an_allowed_host_is_fine() -> None:
    runtime = _runtime(_RedirectingAdapter())
    created = await runtime.create_session(MINE, allowed_domains=["example.com"])
    observed = await runtime.navigate(MINE, created["session_id"], created["lease"], "https://example.com/x")
    assert observed.url.startswith("https://docs.example.com/")


async def test_adapter_that_lands_on_loopback_is_caught_even_with_no_allowlist() -> None:
    """An empty allowlist means any *public* host. Loopback is never public."""

    class _LoopbackAdapter(FakeBrowserEngine):
        async def navigate(self, page: FakePage, url: str) -> None:
            page.url = "http://169.254.169.254/latest/meta-data/"
            page.generation += 1

    runtime = _runtime(_LoopbackAdapter())
    created = await runtime.create_session(MINE)
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(MINE, created["session_id"], created["lease"], "https://example.com/x")


async def test_refused_redirect_does_not_consume_budget() -> None:
    runtime = _runtime(_LyingAdapter())
    created = await runtime.create_session(MINE, allowed_domains=["example.com"])
    sid, lease = created["session_id"], created["lease"]
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(MINE, sid, lease, "https://example.com/x")
    assert runtime._sessions[(MINE, sid)].steps == 0


# ============================ homograph and IDN ===============================


@pytest.mark.parametrize(
    "host",
    [
        "ex\u0430mple.com",  # Cyrillic 'а' (U+0430) for Latin 'a'
        "\uff45\uff58\uff41\uff4d\uff50\uff4c\uff45.com",  # fullwidth
        "xn--exmple-cua.com",  # punycode of the Cyrillic form
        "example.com\u3002",  # ideographic full stop
        "example\u200b.com",  # zero-width space
        "\u0435xample.com",  # Cyrillic 'е'
        "exam\u0440le.com",  # Cyrillic 'р'
        "apple.com",  # different domain entirely
    ],
)
def test_homograph_and_lookalike_hosts_are_not_the_allowed_host(host: str) -> None:
    assert host_allowed(host, ["example.com"]) is False, repr(host)


def test_host_allowed_is_case_and_trailing_dot_insensitive_only() -> None:
    assert host_allowed("ExAmPlE.CoM", ["example.com"]) is True
    assert host_allowed("example.com.", ["example.com"]) is True
    assert host_allowed("example.com..", ["example.com"]) is True
    # Only the boundary dot is forgiving; an internal difference is not.
    assert host_allowed("exa mple.com", ["example.com"]) is False


async def test_homograph_navigation_is_blocked() -> None:
    runtime = _runtime(FakeBrowserEngine())
    created = await runtime.create_session(MINE, allowed_domains=["example.com"])
    with pytest.raises(BrowserDomainBlocked):
        await runtime.navigate(MINE, created["session_id"], created["lease"], "https://ex\u0430mple.com/x")


# ============================ error contract ==================================


def test_dashboard_never_leaks_the_key(client) -> None:
    response = client.get("/browser", headers={"Host": "localhost"})
    assert KEY not in response.text
    response = client.get("/browser", headers={"X-API-Key": "wrong", "Host": "localhost"})
    assert "wrong" not in response.text
    assert KEY not in response.text


def test_dashboard_accepts_port_qualified_host_allowlist_entries(runtime) -> None:
    settings = _settings(allowed_hosts="localhost:8765,[::1]:8765")
    registry = ApiKeyRegistry(settings.api_key_map)
    client = create_test_dashboard(settings, registry, runtime=runtime)
    for host in ("localhost:8765", "[::1]:8765"):
        assert client.get("/browser", headers={"X-API-Key": KEY, "Host": host}).status_code == 200
    assert client.get("/browser", headers={"X-API-Key": KEY, "Host": "127.0.0.1:8765"}).status_code in {401, 403}


def test_dashboard_rejects_non_object_json_body(client) -> None:
    response = client.post(
        "/browser/api/execute",
        content=b'["not", "an", "object"]',
        headers={**MUTATE, "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "body must be a JSON object"
