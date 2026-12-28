"""Tray discoverability and the loopback desktop companion (``weblens tray``).

The tray icon is the only way a person discovers what the browser agent is
doing without reading JSON. Two things make that work on Windows 11:

* a distinct lens icon plus a one-time balloon, because new tray icons start
  inside the hidden overflow flyout (and survive Explorer restarts via the
  ``TaskbarCreated`` broadcast);
* a key-less loopback dashboard, because a browser navigation cannot attach
  an API-key header and the tray click must land on the live feed instead of
  a sign-in form.

Both are guarded: local access is refused on a non-loopback bind, refuses
cross-site pages, and mutating routes still require the CSRF header plus a
same-origin Origin.
"""

from __future__ import annotations

import ctypes
import types
from typing import Any

import pytest

from weblens import cli, tray
from weblens.browser.dashboard import create_test_dashboard
from weblens.config import Settings
from weblens.tenancy import ApiKeyRegistry

HOST = {"Host": "localhost"}


class FakeRuntime:
    """Async stand-in that records the tenant every dashboard route sees."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_sessions(self, tenant: str):
        self.calls.append(("list_sessions", tenant))
        return [{"session_id": "sess1", "lease": "lease1", "epoch": 1}]

    async def list_approvals(self, tenant: str):
        self.calls.append(("list_approvals", tenant))
        return []

    async def observe(self, tenant: str, session_id: str, lease: str, *, record: bool = True):
        self.calls.append(("observe", tenant, session_id, lease, record))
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

    def activity(self, tenant: str, *, since: int = 0, limit: int = 200):
        self.calls.append(("activity", tenant, since, limit))
        return [{"seq": 1, "event": "navigate", "summary": "example.com", "intent": "email"}]

    def activity_cursor(self) -> int:
        return 1


def _local_settings(tmp_path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "browser_agent_enabled": True,
        "browser_dashboard_enabled": True,
        "browser_dashboard_local_access": True,
        "cache_dir": tmp_path / "cache",
        "api_keys": "",
    }
    base.update(overrides)
    return Settings(**base)


# --- local-access dashboard ---------------------------------------------------


def test_local_dashboard_admits_same_origin_as_default_tenant(tmp_path) -> None:
    runtime = FakeRuntime()
    client = create_test_dashboard(_local_settings(tmp_path), ApiKeyRegistry({}), runtime=runtime)

    page = client.get("/browser", headers={**HOST, "Accept": "text/html"})
    assert page.status_code == 200
    assert "AI activity" in page.text
    assert "WebLens sign in" not in page.text

    activity = client.get("/browser/api/activity", headers={**HOST, "Sec-Fetch-Site": "same-origin"})
    assert activity.status_code == 200
    assert activity.json()["events"][0]["summary"] == "example.com"
    assert ("activity", "default", 0, 200) in runtime.calls


@pytest.mark.parametrize(
    "headers",
    [
        {**HOST, "Origin": "http://evil.example"},
        {**HOST, "Sec-Fetch-Site": "cross-site"},
        {"Host": "evil.example"},
    ],
)
def test_local_dashboard_refuses_cross_site_and_foreign_host(tmp_path, headers: dict[str, str]) -> None:
    runtime = FakeRuntime()
    client = create_test_dashboard(_local_settings(tmp_path), ApiKeyRegistry({}), runtime=runtime)
    response = client.get("/browser/api/activity", headers=headers)
    assert response.status_code in {401, 403}
    assert runtime.calls == []


def test_local_dashboard_mutations_still_need_csrf_and_same_origin(tmp_path) -> None:
    runtime = FakeRuntime()
    client = create_test_dashboard(_local_settings(tmp_path), ApiKeyRegistry({}), runtime=runtime)
    body = {"session_id": "sess1", "lease": "lease1"}

    no_csrf = client.post(
        "/browser/api/observe",
        json=body,
        headers={**HOST, "Origin": "http://localhost"},
    )
    assert no_csrf.status_code == 403
    assert "missing CSRF header" in no_csrf.text

    cross_origin = client.post(
        "/browser/api/observe",
        json=body,
        headers={**HOST, "Origin": "http://evil.example", "X-WebLens-CSRF": "1"},
    )
    assert cross_origin.status_code in {401, 403}
    assert runtime.calls == []

    ok = client.post(
        "/browser/api/observe",
        json=body,
        headers={**HOST, "Origin": "http://localhost", "X-WebLens-CSRF": "1"},
    )
    assert ok.status_code == 200
    assert ("observe", "default", "sess1", "lease1", False) in runtime.calls


def test_local_access_flag_off_restores_the_sign_in_form(tmp_path) -> None:
    settings = _local_settings(tmp_path, browser_dashboard_local_access=False)
    client = create_test_dashboard(settings, ApiKeyRegistry({}), runtime=FakeRuntime())
    page = client.get("/browser", headers={**HOST, "Accept": "text/html"})
    assert page.status_code == 200
    assert "WebLens sign in" in page.text
    assert client.get("/browser/api/activity", headers=HOST).status_code == 401


def test_mount_allows_keyless_registry_only_with_local_access(tmp_path, capsys) -> None:
    from starlette.applications import Starlette

    service = types.SimpleNamespace(browser_runtime=object())
    enabled = _local_settings(tmp_path)
    app = Starlette()
    assert cli._mount_browser_dashboard(app, enabled, ApiKeyRegistry({}), service) is True
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/browser" in paths and "/browser/api/activity" in paths

    disabled = enabled.model_copy(update={"browser_dashboard_local_access": False})
    app2 = Starlette()
    assert cli._mount_browser_dashboard(app2, disabled, ApiKeyRegistry({}), service) is False
    assert "no API key registry" in capsys.readouterr().err


def test_tray_precondition_accepts_local_access_without_a_registry() -> None:
    settings = types.SimpleNamespace(
        browser_agent_enabled=True,
        browser_dashboard_enabled=True,
        browser_dashboard_local_access=True,
    )
    assert cli._tray_precondition_error(settings, ApiKeyRegistry({})) is None


# --- `weblens tray` wiring -----------------------------------------------------


def _stub_quickstart(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> dict[str, Any]:
    import uvicorn
    from starlette.applications import Starlette

    import weblens.mcp_server as mcp_server

    seen: dict[str, Any] = {}

    class FakeService:
        def __init__(self, settings: Any = None) -> None:
            seen["service_settings"] = settings

        async def prewarm(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class FakeMcpServer:
        def streamable_http_app(self, **kwargs: Any) -> Starlette:
            return Starlette()

    class FakeUvicornServer:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.should_exit = False

        async def startup(self, sockets: Any = None) -> None:
            pass

        async def serve(self, sockets: Any = None) -> None:
            await self.startup(sockets=sockets)

    class Handle:
        def stop(self) -> None:
            seen["stopped"] = True

    monkeypatch.setattr(cli, "Settings", lambda: settings)
    monkeypatch.setattr(cli, "WebLens", FakeService)
    monkeypatch.setattr(cli, "_mount_browser_dashboard", lambda *a, **k: True)
    monkeypatch.setattr(mcp_server, "build_server", lambda *a, **k: FakeMcpServer())
    monkeypatch.setattr(uvicorn, "Server", FakeUvicornServer)
    monkeypatch.setattr("weblens.tray.start_tray", lambda *a, **k: Handle())
    return seen


def test_tray_command_enables_local_dashboard_on_loopback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path
) -> None:
    settings = _local_settings(
        tmp_path=tmp_path,
        browser_agent_enabled=False,
        browser_dashboard_enabled=False,
        browser_dashboard_local_access=False,
        api_keys="",
    )
    seen = _stub_quickstart(monkeypatch, settings)
    args = cli._build_parser().parse_args(["tray", "--host", "127.0.0.1", "--port", "8799"])
    assert cli._serve_tray_quickstart(args) == 0
    err = capsys.readouterr().err
    assert seen["service_settings"].browser_dashboard_local_access is True
    assert "loopback dashboard opens without sign-in" in err


def test_tray_command_never_enables_local_access_on_a_remote_bind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path
) -> None:
    settings = _local_settings(
        tmp_path=tmp_path,
        browser_agent_enabled=False,
        browser_dashboard_enabled=False,
        browser_dashboard_local_access=False,
        api_keys="",
    )
    seen = _stub_quickstart(monkeypatch, settings)
    args = cli._build_parser().parse_args(["tray", "--host", "0.0.0.0", "--port", "8799"])
    assert cli._serve_tray_quickstart(args) == 0
    err = capsys.readouterr().err
    assert seen["service_settings"].browser_dashboard_local_access is False
    assert "loopback dashboard opens without sign-in" not in err


def test_serve_http_refuses_local_access_on_non_loopback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path
) -> None:
    settings = _local_settings(
        tmp_path=tmp_path,
        api_keys='{"me":"configured-key-123"}',
        http_token=None,
        browser_dashboard_local_access=True,
    )
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    args = cli._build_parser().parse_args(["serve", "--http", "--host", "0.0.0.0", "--port", "8799"])
    assert cli._serve_http(args) == 2
    assert "only allowed on a loopback bind" in capsys.readouterr().err


# --- tray visibility helpers ---------------------------------------------------


def test_tray_tooltip_says_what_the_icon_does() -> None:
    tip = tray.tray_tooltip("WebLens")
    assert tip == "WebLens — click to watch the AI browse"
    assert len(tip) <= 127
    assert len(tray.tray_tooltip("x" * 500)) <= 127


def test_lens_icon_glyph_is_drawn_in_accent_blue() -> None:
    pixels, rgb = tray._lens_icon_pixels(32)
    assert rgb == (0x58, 0xA6, 0xFF)
    assert len(pixels) == 32 and all(len(row) == 32 for row in pixels)
    assert any(any(row) for row in pixels)
    # Not a solid block: the lens has a hollow middle and a handle.
    assert not all(all(row) for row in pixels)


def _icon_libs(fail_bitmap: bool = False) -> tuple[Any, Any, dict[str, list[Any]]]:
    calls: dict[str, list[Any]] = {"CreateBitmap": [], "CreateIconIndirect": [], "DeleteObject": []}

    def create_bitmap(w: int, h: int, planes: int, bpp: int, bits: bytes) -> int:
        calls["CreateBitmap"].append((w, h, planes, bpp, len(bits)))
        if fail_bitmap:
            return 0
        return 50 + len(calls["CreateBitmap"])

    def create_icon(ptr: Any) -> int:
        calls["CreateIconIndirect"].append(ptr)
        return 777

    def delete_object(handle: int) -> int:
        calls["DeleteObject"].append(handle)
        return 1

    user32 = types.SimpleNamespace(
        CreateBitmap=create_bitmap,
        CreateIconIndirect=create_icon,
        DeleteObject=delete_object,
    )
    kernel32 = types.SimpleNamespace(GetModuleHandleW=lambda *a: 99)
    return user32, kernel32, calls


def test_make_tray_icon_builds_colour_and_mask_bitmaps() -> None:
    user32, kernel32, calls = _icon_libs()
    assert tray._make_tray_icon(user32, kernel32) == 777
    assert [c[:4] for c in calls["CreateBitmap"]] == [(32, 32, 1, 1), (32, 32, 1, 32)]
    assert calls["CreateBitmap"][0][4] == 128  # 1bpp mask, 32 rows * 4 bytes
    assert calls["CreateBitmap"][1][4] == 4096  # 32bpp colour
    assert len(calls["DeleteObject"]) == 2
    assert len(calls["CreateIconIndirect"]) == 1


def test_make_tray_icon_falls_back_to_the_generic_icon() -> None:
    assert tray._make_tray_icon(types.SimpleNamespace(), types.SimpleNamespace()) is None
    user32, kernel32, calls = _icon_libs(fail_bitmap=True)
    assert tray._make_tray_icon(user32, kernel32) is None
    assert calls["CreateIconIndirect"] == []
    assert calls["DeleteObject"] == []


def _tray_libs(register_msg: int = 0xC123) -> tuple[Any, dict[str, list[Any]], dict[str, Any]]:
    calls: dict[str, list[Any]] = {}
    seen: dict[str, Any] = {}

    def rec(name: str, default: Any = 1):
        def impl(*args: Any) -> Any:
            calls.setdefault(name, []).append(args)
            return default

        return impl

    def shell_notify(flag: int, ptr: Any) -> int:
        calls.setdefault("Shell_NotifyIconW", []).append((flag,))
        if flag == tray._NIM_ADD and "nid" not in seen:
            nid = ptr._obj
            seen["nid"] = {
                "flags": nid.uFlags,
                "tip": str(nid.szTip),
                "info_title": str(nid.szInfoTitle),
                "info": str(nid.szInfo),
                "icon": nid.hIcon,
            }
        return 1

    user32 = types.SimpleNamespace(
        DefWindowProcW=rec("DefWindowProcW", 7),
        RegisterClassExW=rec("RegisterClassExW", 1),
        CreateWindowExW=rec("CreateWindowExW", 42),
        DestroyWindow=rec("DestroyWindow", 1),
        LoadIconW=rec("LoadIconW", 9),
        CreatePopupMenu=rec("CreatePopupMenu", 77),
        AppendMenuW=rec("AppendMenuW", 1),
        TrackPopupMenu=rec("TrackPopupMenu", 0),
        DestroyMenu=rec("DestroyMenu", 1),
        GetCursorPos=rec("GetCursorPos", 1),
        SetForegroundWindow=rec("SetForegroundWindow", 1),
        PostMessageW=rec("PostMessageW", 1),
        PostQuitMessage=rec("PostQuitMessage", 0),
        GetMessageW=rec("GetMessageW", 0),
        TranslateMessage=rec("TranslateMessage", 1),
        DispatchMessageW=rec("DispatchMessageW", 1),
        RegisterWindowMessageW=rec("RegisterWindowMessageW", register_msg),
        CreateBitmap=rec("CreateBitmap", 55),
        CreateIconIndirect=rec("CreateIconIndirect", 777),
        DeleteObject=rec("DeleteObject", 1),
    )
    kernel32 = types.SimpleNamespace(
        GetModuleHandleW=rec("GetModuleHandleW", 99),
        GetLastError=rec("GetLastError", 0),
        GlobalAlloc=rec("GlobalAlloc", 0),
        GlobalLock=rec("GlobalLock", 0),
        GlobalUnlock=rec("GlobalUnlock", 0),
        GlobalFree=rec("GlobalFree", 0),
    )
    shell32 = types.SimpleNamespace(Shell_NotifyIconW=shell_notify)
    libs = types.SimpleNamespace(user32=user32, kernel32=kernel32, shell32=shell32)
    return libs, calls, seen


def test_tray_icon_uses_lens_balloon_and_readds_after_taskbar_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    libs, calls, seen = _tray_libs()
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    obj = tray._WindowsTray("http://127.0.0.1:8765/browser", title="WebLens")
    obj._create()

    assert obj._taskbar_created_msg == 0xC123
    nid = seen["nid"]
    assert nid["flags"] & tray._NIF_INFO
    assert nid["tip"] == tray.tray_tooltip("WebLens")
    assert nid["info_title"] == tray._BALLOON_TITLE
    assert "Click ^" in nid["info"] or "^" in nid["info"]
    assert nid["icon"] == 777  # the drawn lens icon, not the generic fallback

    # Explorer restarted: re-add the icon so it does not vanish silently.
    assert obj._wndproc(42, 0xC123, 0, 0) == 0
    assert [c[0] for c in calls["Shell_NotifyIconW"]] == [tray._NIM_ADD, tray._NIM_ADD]
    obj._cleanup()
