"""System-tray companion: URL building, launcher selection, menu model, CLI wiring.

The native Win32 callbacks are not exercised here (the suite must pass on
headless Linux and Windows CI); the platform-independent logic around them is,
plus the CLI flag and the Quit -> uvicorn shutdown bridge.
"""

from __future__ import annotations

import argparse
import ctypes
import threading
import types
from typing import Any

import pytest

from weblens import cli, tray
from weblens.tray import (
    TrayHandle,
    browser_commands,
    dashboard_url,
    dispatch_command,
    menu_spec,
    open_dashboard,
    set_clipboard_text,
    start_tray,
    tray_supported,
)

# --- URL building --------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "port", "scheme", "expected"),
    [
        ("127.0.0.1", 8765, "http", "http://127.0.0.1:8765/browser"),
        ("localhost", 9000, "http", "http://localhost:9000/browser"),
        ("0.0.0.0", 8765, "http", "http://127.0.0.1:8765/browser"),
        ("::", 8765, "http", "http://[::1]:8765/browser"),
        ("::1", 8811, "https", "https://[::1]:8811/browser"),
        ("[::1]", 8811, "http", "http://[::1]:8811/browser"),
        ("http://localhost:9999/ignored", 8765, "http", "http://localhost:9999/browser"),
        ("https://dash.local/", 443, "http", "https://dash.local:443/browser"),
        ("", 8765, "http", "http://127.0.0.1:8765/browser"),
    ],
)
def test_dashboard_url_normalises_hosts(host: str, port: int, scheme: str, expected: str) -> None:
    assert dashboard_url(host, port, scheme=scheme) == expected


@pytest.mark.parametrize("bad_port", [0, -1, 70000, "abc", None])
def test_dashboard_url_rejects_invalid_port(bad_port: Any) -> None:
    with pytest.raises(ValueError):
        dashboard_url("127.0.0.1", bad_port)


@pytest.mark.parametrize("bad_host", ["example.com/path", "a?b", "user@host", "host name"])
def test_dashboard_url_rejects_hosts_with_url_syntax(bad_host: str) -> None:
    with pytest.raises(ValueError):
        dashboard_url(bad_host, 8765)


def test_dashboard_url_unknown_scheme_falls_back_to_http() -> None:
    assert dashboard_url("127.0.0.1", 8765, scheme="file") == "http://127.0.0.1:8765/browser"


# --- launcher ------------------------------------------------------------------


def test_browser_commands_prefers_edge_then_chrome_windows() -> None:
    env = {
        "ProgramFiles(x86)": r"C:\Program Files (x86)",
        "ProgramFiles": r"C:\Program Files",
        "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
    }
    edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    commands = browser_commands(
        "http://127.0.0.1:8765/browser",
        env=env,
        platform="win32",
        exists=lambda p: p in {edge, chrome},
        which=lambda name: None,
    )
    assert [cmd[0] for cmd in commands] == [edge, chrome]
    assert commands[0][1] == "--app=http://127.0.0.1:8765/browser"
    assert commands[0][2] == "--no-first-run"
    assert "--no-default-browser-check" in commands[1]


def test_browser_commands_uses_which_and_other_platforms() -> None:
    commands = browser_commands(
        "https://localhost:9000/browser",
        env={},
        platform="linux",
        exists=lambda p: False,
        which=lambda name: "/usr/bin/google-chrome" if name == "google-chrome" else None,
    )
    assert commands == [
        [
            "/usr/bin/google-chrome",
            "--app=https://localhost:9000/browser",
            "--no-first-run",
            "--no-default-browser-check",
        ]
    ]
    mac = browser_commands(
        "http://127.0.0.1:8765/browser",
        env={},
        platform="darwin",
        exists=lambda p: p.startswith("/Applications/Microsoft Edge"),
        which=lambda name: None,
    )
    assert len(mac) == 1 and mac[0][0].endswith("Microsoft Edge")


def test_browser_commands_rejects_non_http_url() -> None:
    with pytest.raises(ValueError):
        browser_commands("javascript:alert(1)", env={}, platform="linux", exists=lambda p: False, which=lambda n: None)


def test_browser_commands_empty_when_no_browser_installed() -> None:
    assert (
        browser_commands(
            "http://127.0.0.1:8765/browser",
            env={},
            platform="win32",
            exists=lambda p: False,
            which=lambda n: None,
        )
        == []
    )


def test_open_dashboard_prefers_app_window() -> None:
    spawned: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> object:
        spawned.append(cmd)
        return object()

    result = open_dashboard(
        "http://127.0.0.1:8765/browser",
        platform="win32",
        env={},
        exists=lambda p: False,
        which=lambda name: r"C:\Edge\msedge.exe" if name == "msedge" else None,
        popen=fake_popen,
        open_url=lambda url: pytest.fail("default browser must not be used when app window works"),
    )
    assert result == "app-window"
    assert spawned and spawned[0][0] == r"C:\Edge\msedge.exe"


def test_open_dashboard_falls_back_to_default_browser() -> None:
    tried: list[str] = []

    def failing_popen(cmd: list[str], **kwargs: Any) -> object:
        tried.append(cmd[0])
        raise OSError("blocked")

    opened: list[str] = []
    result = open_dashboard(
        "http://127.0.0.1:8765/browser",
        platform="win32",
        env={},
        exists=lambda p: False,
        which=lambda name: r"C:\Edge\msedge.exe" if name == "msedge" else None,
        popen=failing_popen,
        open_url=lambda url: opened.append(url) or True,
    )
    assert tried == [r"C:\Edge\msedge.exe"]
    assert opened == ["http://127.0.0.1:8765/browser"]
    assert result == "default-browser"


def test_open_dashboard_reports_unavailable() -> None:
    result = open_dashboard(
        "http://127.0.0.1:8765/browser",
        platform="linux",
        env={},
        exists=lambda p: False,
        which=lambda name: None,
        popen=lambda cmd, **kwargs: pytest.fail("nothing to spawn"),
        open_url=lambda url: False,
    )
    assert result == "unavailable"

    def exploding(url: str) -> bool:
        raise RuntimeError("no desktop")

    result = open_dashboard(
        "http://127.0.0.1:8765/browser",
        platform="linux",
        env={},
        exists=lambda p: False,
        which=lambda name: None,
        open_url=exploding,
    )
    assert result == "unavailable"


# --- menu + dispatch -----------------------------------------------------------


def test_menu_spec_and_dispatch() -> None:
    spec = menu_spec()
    assert spec == [
        ("Open WebLens live activity", "open"),
        ("Copy dashboard link", "copy"),
        ("Quit WebLens tray", "quit"),
    ]
    calls: list[str] = []
    handlers = {
        "on_open": lambda: calls.append("open"),
        "on_copy": lambda: calls.append("copy"),
        "on_quit": lambda: calls.append("quit"),
    }
    assert dispatch_command("open", **handlers) is True
    assert dispatch_command("copy", **handlers) is True
    assert dispatch_command("quit", **handlers) is True
    assert calls == ["open", "copy", "quit"]
    assert dispatch_command("explode", **handlers) is False
    assert dispatch_command("open") is False
    assert dispatch_command("open", on_open=lambda: 1 / 0) is False


# --- platform gates ------------------------------------------------------------


def test_tray_supported_platforms() -> None:
    assert tray_supported("win32") is True
    assert tray_supported("linux") is False
    assert tray_supported("darwin") is False


def test_start_tray_rejects_non_windows() -> None:
    with pytest.raises(RuntimeError, match="only supported on Windows"):
        start_tray("http://127.0.0.1:8765/browser", platform="linux")


def test_start_tray_validates_url() -> None:
    with pytest.raises(ValueError):
        start_tray("file:///etc/passwd", platform="win32")


def test_set_clipboard_text_non_windows_is_false() -> None:
    assert set_clipboard_text("http://127.0.0.1:8765/browser", platform="linux") is False


def test_tray_handle_stop_is_idempotent_and_waits() -> None:
    stopped = threading.Event()
    release = threading.Event()

    def stop_fn() -> None:
        stopped.set()
        release.set()

    def run() -> None:
        release.wait(timeout=2.0)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    handle = TrayHandle(stop_fn, thread)
    assert handle.alive is True
    handle.stop()
    handle.stop()
    assert stopped.is_set()
    assert handle.wait(timeout=2.0) is True
    assert handle.alive is False


# --- CLI wiring ----------------------------------------------------------------


def test_parser_accepts_serve_tray_flag() -> None:
    args = cli._build_parser().parse_args(["serve", "--http", "--tray"])
    assert args.http is True and args.tray is True
    assert cli._build_parser().parse_args(["serve"]).tray is False


def test_serve_tray_flag_requires_http(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    settings = types.SimpleNamespace(log_level="INFO", http_host="127.0.0.1", http_port=8765, http_token=None)
    monkeypatch.setattr("weblens.cli.Settings", lambda: settings)
    ns = argparse.Namespace(
        http=False,
        tray=True,
        host=None,
        port=None,
        token=None,
        allow_insecure=False,
        stateful=False,
        profile="core",
        log_level=None,
    )
    assert cli._serve_http(ns) == 2
    assert "--tray requires --http" in capsys.readouterr().err


def test_main_serve_tray_without_http_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    # The CLI dispatch must reject this before starting the stdio server; the
    # guard inside _serve_http alone was unreachable without --http.
    assert cli.main(["serve", "--tray", "--port", "8765"]) == 2
    err = capsys.readouterr().err
    assert "--tray requires --http so the live activity dashboard is reachable" in err


def test_start_serve_tray_wires_quit_to_uvicorn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}
    sentinel = object()

    def fake_start_tray(url: str, *, title: str = "", on_quit: Any = None) -> Any:
        captured["url"] = url
        captured["title"] = title
        captured["on_quit"] = on_quit
        return sentinel

    monkeypatch.setattr("weblens.tray.start_tray", fake_start_tray)
    settings = types.SimpleNamespace(browser_agent_enabled=True, browser_dashboard_enabled=True)
    uv = types.SimpleNamespace(should_exit=False)
    handle = cli._start_serve_tray(settings, "0.0.0.0", 8765, uv)
    assert handle is sentinel
    assert captured["url"] == "http://127.0.0.1:8765/browser"
    assert captured["title"] == "WebLens"
    assert uv.should_exit is False
    captured["on_quit"]()
    assert uv.should_exit is True
    out = capsys.readouterr().err
    assert "tray icon active" in out and "http://127.0.0.1:8765/browser" in out


def test_start_serve_tray_warns_when_dashboard_not_mounted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("weblens.tray.start_tray", lambda *a, **k: object())
    settings = types.SimpleNamespace(browser_agent_enabled=False, browser_dashboard_enabled=False)
    uv = types.SimpleNamespace(should_exit=False)
    assert cli._start_serve_tray(settings, "127.0.0.1", 8765, uv) is not None
    assert "tray dashboard is not mounted" in capsys.readouterr().err


def test_start_serve_tray_reports_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no shell")

    monkeypatch.setattr("weblens.tray.start_tray", boom)
    settings = types.SimpleNamespace(browser_agent_enabled=True, browser_dashboard_enabled=True)
    uv = types.SimpleNamespace(should_exit=False)
    assert cli._start_serve_tray(settings, "127.0.0.1", 8765, uv) is None
    assert "tray icon unavailable" in capsys.readouterr().err
    assert tray.tray_supported("win32") is True


def test_browser_commands_ignores_which_failures() -> None:
    def exploding_which(name: str) -> str | None:
        raise OSError("which failed")

    commands = browser_commands(
        "http://127.0.0.1:8765/browser",
        env={},
        platform="linux",
        exists=lambda p: False,
        which=exploding_which,
    )
    assert commands == []


def test_start_tray_delegates_to_windows_implementation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    sentinel = object()

    class FakeWindowsTray:
        def __init__(self, url: str, *, title: str = "", on_quit: Any = None) -> None:
            captured.update(url=url, title=title, on_quit=on_quit)

        def start(self) -> Any:
            return sentinel

    monkeypatch.setattr(tray, "_WindowsTray", FakeWindowsTray)
    callback = lambda: None  # noqa: E731 - identity check only
    handle = start_tray("http://127.0.0.1:8765/browser", title="Lens", on_quit=callback, platform="win32")
    assert handle is sentinel
    assert captured == {
        "url": "http://127.0.0.1:8765/browser",
        "title": "Lens",
        "on_quit": callback,
    }


# --- Win32 paths with fake ctypes (run everywhere, touch no real desktop) -----


def _win32_libs(
    **overrides: Any,
) -> tuple[types.SimpleNamespace, dict[str, list[tuple[Any, ...]]], list[int]]:
    """Build fake user32/kernel32/shell32 objects that record every call."""
    calls: dict[str, list[tuple[Any, ...]]] = {}
    messages: list[int] = list(overrides.pop("messages", [1, 0]))

    def rec(name: str, default: Any = 1):
        def impl(*args: Any) -> Any:
            calls.setdefault(name, []).append(args)
            value = overrides.get(name, default)
            return value(*args) if callable(value) else value

        return impl

    def get_message(*args: Any) -> int:
        calls.setdefault("GetMessageW", []).append(args)
        return messages.pop(0) if messages else 0

    def get_cursor_pos(ptr: Any) -> int:
        calls.setdefault("GetCursorPos", []).append((ptr,))
        point = ptr._obj
        point.x = 10
        point.y = 20
        return 1

    user32 = types.SimpleNamespace(
        DefWindowProcW=rec("DefWindowProcW", 7),
        RegisterClassExW=rec("RegisterClassExW"),
        CreateWindowExW=rec("CreateWindowExW", 42),
        DestroyWindow=rec("DestroyWindow"),
        LoadIconW=rec("LoadIconW", 9),
        CreatePopupMenu=rec("CreatePopupMenu", 77),
        AppendMenuW=rec("AppendMenuW"),
        TrackPopupMenu=rec("TrackPopupMenu", 0),
        DestroyMenu=rec("DestroyMenu"),
        GetCursorPos=get_cursor_pos,
        SetForegroundWindow=rec("SetForegroundWindow"),
        PostMessageW=rec("PostMessageW"),
        PostQuitMessage=rec("PostQuitMessage", 0),
        GetMessageW=get_message,
        TranslateMessage=rec("TranslateMessage"),
        DispatchMessageW=rec("DispatchMessageW"),
        OpenClipboard=rec("OpenClipboard"),
        EmptyClipboard=rec("EmptyClipboard"),
        CloseClipboard=rec("CloseClipboard"),
        SetClipboardData=rec("SetClipboardData"),
    )
    kernel32 = types.SimpleNamespace(
        GetModuleHandleW=rec("GetModuleHandleW", 99),
        GetLastError=rec("GetLastError", 0),
        GlobalAlloc=rec("GlobalAlloc", 0),
        GlobalLock=rec("GlobalLock", 0),
        GlobalUnlock=rec("GlobalUnlock", 0),
        GlobalFree=rec("GlobalFree", 0),
    )
    shell32 = types.SimpleNamespace(Shell_NotifyIconW=rec("Shell_NotifyIconW"))
    return types.SimpleNamespace(user32=user32, kernel32=kernel32, shell32=shell32), calls, messages


def test_set_clipboard_text_windows_success(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = ctypes.create_unicode_buffer(64)
    sizes: list[int] = []

    def alloc(*args: Any) -> int:
        sizes.append(args[1])
        return ctypes.addressof(buf)

    libs, calls, _messages = _win32_libs(
        GlobalAlloc=alloc,
        GlobalLock=lambda handle: handle,
        GlobalUnlock=1,
        GlobalFree=1,
        OpenClipboard=1,
        SetClipboardData=lambda fmt, handle: handle,
    )
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    assert set_clipboard_text("hello", platform="win32") is True
    assert ctypes.wstring_at(ctypes.addressof(buf)) == "hello"
    assert sizes == [(len("hello") + 1) * ctypes.sizeof(ctypes.c_wchar)]
    assert calls["EmptyClipboard"] and calls["CloseClipboard"]
    assert calls["SetClipboardData"][0][0] == tray._CF_UNICODETEXT


@pytest.mark.parametrize(
    "overrides",
    [
        {"GlobalAlloc": 0},
        {"GlobalAlloc": "alloc", "GlobalLock": 0},
        {"GlobalAlloc": "alloc", "GlobalLock": "echo", "OpenClipboard": 0},
        {"GlobalAlloc": "alloc", "GlobalLock": "echo", "OpenClipboard": 1, "SetClipboardData": 0},
    ],
)
def test_set_clipboard_text_windows_failure_branches(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    buf = ctypes.create_unicode_buffer(64)
    table = dict(overrides)
    if table.get("GlobalAlloc") == "alloc":
        table["GlobalAlloc"] = lambda *args: ctypes.addressof(buf)
    if table.get("GlobalLock") == "echo":
        table["GlobalLock"] = lambda handle: handle
    libs, calls, _messages = _win32_libs(**table)
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    assert set_clipboard_text("hello", platform="win32") is False
    if table.get("GlobalAlloc") == 0:
        assert "GlobalLock" not in calls
    elif table.get("GlobalLock") == 0 or table.get("OpenClipboard") == 0:
        assert calls["GlobalFree"]
    else:
        assert calls["GlobalFree"]
        assert calls["CloseClipboard"]


def test_set_clipboard_text_windows_without_windll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctypes, "windll", object(), raising=False)
    assert set_clipboard_text("hello", platform="win32") is False


def test_windows_tray_create_loop_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    libs, calls, _messages = _win32_libs()
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    obj = tray._WindowsTray("http://127.0.0.1:8765/browser", title="Lens")
    obj._create()
    assert obj._hwnd == 42
    assert obj._icon_added is True
    assert calls["Shell_NotifyIconW"][0][0] == tray._NIM_ADD
    assert calls["RegisterClassExW"]

    obj._loop()
    assert len(calls["GetMessageW"]) == 2
    assert len(calls["TranslateMessage"]) == 1
    assert len(calls["DispatchMessageW"]) == 1

    obj._cleanup()
    assert obj._icon_added is False
    assert obj._hwnd is None
    assert calls["Shell_NotifyIconW"][-1][0] == tray._NIM_DELETE


def test_windows_tray_create_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    libs, _calls, _messages = _win32_libs(CreateWindowExW=0, GetLastError=5)
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    first = tray._WindowsTray("http://127.0.0.1:8765/browser")
    with pytest.raises(OSError, match="error 5"):
        first._create()
    assert first._hwnd is None

    libs2, calls2, _messages2 = _win32_libs(Shell_NotifyIconW=0)
    monkeypatch.setattr(ctypes, "windll", libs2, raising=False)
    second = tray._WindowsTray("http://127.0.0.1:8765/browser")
    with pytest.raises(OSError, match="Shell_NotifyIconW") as info:
        second._create()
    assert "error 0" in str(info.value)
    assert second._hwnd is None
    assert second._icon_added is False
    assert calls2["DestroyWindow"][0] == (42,)

    # ERROR_ACCESS_DENIED (5) is what a low-integrity/sandboxed process gets.
    libs3, _calls3, _messages3 = _win32_libs(Shell_NotifyIconW=0, GetLastError=5)
    monkeypatch.setattr(ctypes, "windll", libs3, raising=False)
    third = tray._WindowsTray("http://127.0.0.1:8765/browser")
    with pytest.raises(OSError, match="access denied by the desktop shell"):
        third._create()


def test_windows_tray_wndproc_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    libs, calls, _messages = _win32_libs()
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    url = "http://127.0.0.1:8765/browser"
    obj = tray._WindowsTray(url)
    obj._create()

    opened = threading.Event()
    opened_urls: list[str] = []

    def fake_open(target: str) -> str:
        opened_urls.append(target)
        opened.set()
        return "app-window"

    monkeypatch.setattr(tray, "open_dashboard", fake_open)
    assert obj._wndproc(42, tray._WM_TRAY_ICON, 0, tray._WM_LBUTTONUP) == 0
    assert opened.wait(timeout=2.0)
    assert opened_urls == [url]

    copied: list[str] = []
    monkeypatch.setattr(tray, "set_clipboard_text", lambda text, **kw: copied.append(text) or True)
    assert obj._wndproc(42, tray._WM_COMMAND, 2, 0) == 0
    assert copied == [url]
    assert obj._wndproc(42, tray._WM_COMMAND, 99, 0) == 0

    assert obj._wndproc(42, tray._WM_TRAY_ICON, 0, tray._WM_RBUTTONUP) == 0
    assert len(calls["AppendMenuW"]) == 3
    assert calls["AppendMenuW"][0][1:4] == (0, 1, "Open WebLens live activity")
    assert calls["DestroyMenu"][0] == (77,)
    assert calls["SetForegroundWindow"][0] == (42,)

    assert obj._wndproc(42, tray._WM_CLOSE, 0, 0) == 0
    assert calls["DestroyWindow"][0] == (42,)
    assert obj._wndproc(42, tray._WM_DESTROY, 0, 0) == 0
    assert calls["PostQuitMessage"][0] == (0,)
    assert obj._icon_added is False
    assert obj._wndproc(42, 0x1234, 0, 0) == 7
    assert calls["DefWindowProcW"][0][1] == 0x1234


def test_windows_tray_menu_choice_invokes_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    libs, calls, _messages = _win32_libs(TrackPopupMenu=2)
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    url = "http://127.0.0.1:8765/browser"
    obj = tray._WindowsTray(url)
    obj._create()
    copied: list[str] = []
    monkeypatch.setattr(tray, "set_clipboard_text", lambda text, **kw: copied.append(text) or True)
    assert obj._wndproc(42, tray._WM_TRAY_ICON, 0, tray._WM_CONTEXTMENU) == 0
    assert copied == [url]
    assert calls["GetCursorPos"]
    assert calls["TrackPopupMenu"][0][2:4] == (10, 20)
    assert calls["DestroyMenu"]


def test_windows_tray_stop_invoke_open_and_quit(monkeypatch: pytest.MonkeyPatch) -> None:
    libs, calls, _messages = _win32_libs()
    monkeypatch.setattr(ctypes, "windll", libs, raising=False)
    quit_called = threading.Event()
    stopped = threading.Event()
    obj = tray._WindowsTray("http://127.0.0.1:8765/browser", on_quit=quit_called.set)
    obj.stop()  # nothing created yet -> no-op
    assert "PostMessageW" not in calls

    obj._create()
    obj.stop()
    assert calls["PostMessageW"][0] == (42, tray._WM_CLOSE, 0, 0)

    monkeypatch.setattr(obj, "stop", stopped.set)
    obj._invoke("quit")
    assert quit_called.wait(timeout=2.0)
    assert stopped.wait(timeout=2.0)
    obj._invoke("unknown-command")

    def exploding_open(target: str) -> None:
        raise RuntimeError("no browser")

    monkeypatch.setattr(tray, "open_dashboard", exploding_open)
    obj._open_safe()  # must swallow the error


def test_windows_tray_start_and_handle_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    obj = tray._WindowsTray("http://127.0.0.1:8765/browser")
    release = threading.Event()
    obj._create = lambda: None
    obj._loop = lambda: release.wait(timeout=2.0)
    handle = obj.start()
    assert handle.alive is True
    handle.stop()
    release.set()
    assert handle.wait(timeout=2.0) is True
    assert handle.alive is False


def test_windows_tray_start_reports_create_failure() -> None:
    obj = tray._WindowsTray("http://127.0.0.1:8765/browser")

    def boom() -> None:
        raise OSError("no shell")

    obj._create = boom
    with pytest.raises(RuntimeError, match="no shell"):
        obj.start()
