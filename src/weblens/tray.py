"""Opt-in system-tray companion for the local WebLens server.

The browser agent is headless by design. When an operator wants to *watch* what
the agent is doing without keeping a terminal in front of them, this module
puts a small icon in the Windows notification area (taskbar tray):

* left click or **Open WebLens live activity** opens the local dashboard in a
  chromeless app window (Edge/Chrome ``--app=``) when one is installed, and
  falls back to the system default browser otherwise
* **Copy dashboard link** copies the local URL to the clipboard
* **Quit WebLens tray** stops the dashboard server that launched the icon

Discoverability: a new tray icon starts inside Windows 11's hidden overflow
flyout, so the icon shows a one-time balloon at startup pointing there, uses a
distinct lens glyph (drawn at runtime, generic icon as fallback), survives
taskbar restarts via the ``TaskbarCreated`` broadcast, and hovers as
"WebLens — click to watch the AI browse".

It is pure standard library (``ctypes``) and strictly opt-in: nothing imports
this module unless the operator passes ``weblens serve --http --tray``. The
Win32 shell is deliberately thin; the URL normalisation, launcher selection,
menu model and command dispatch are plain functions so they can be unit-tested
on any platform.

Security notes:

* the tray only ever receives the local dashboard base URL; API keys and
  session leases are never placed in the URL or copied to the clipboard
* non-Windows platforms report a clear error instead of silently doing nothing
"""

from __future__ import annotations

import ctypes
import ntpath
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "TrayHandle",
    "browser_commands",
    "dashboard_url",
    "dispatch_command",
    "menu_spec",
    "open_dashboard",
    "set_clipboard_text",
    "start_tray",
    "tray_supported",
]

_HANDLE = ctypes.c_void_p
_UINT = ctypes.c_uint
_BOOL = ctypes.c_int
_DWORD = ctypes.c_uint32
_WORD = ctypes.c_uint16
_LONG = ctypes.c_long
_LRESULT = ctypes.c_ssize_t
_WPARAM = ctypes.c_size_t
_LPARAM = ctypes.c_ssize_t
_WNDPROC_TYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_WNDPROC = _WNDPROC_TYPE(_LRESULT, _HANDLE, _UINT, _WPARAM, _LPARAM)

_TRAY_CLASS = "WebLensTrayWindow"
_TRAY_TITLE = "WebLens"
_TRAY_ICON_ID = 1

_WM_APP = 0x8000
_WM_TRAY_ICON = _WM_APP + 1
_WM_COMMAND = 0x0111
_WM_CLOSE = 0x0010
_WM_DESTROY = 0x0002
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONUP = 0x0205
_WM_CONTEXTMENU = 0x007B

_NIM_ADD = 0x00000000
_NIM_MODIFY = 0x00000001
_NIM_DELETE = 0x00000002
_NIF_MESSAGE = 0x00000001
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004
_NIF_INFO = 0x00000010
_NIIF_INFO = 0x00000001
_MF_STRING = 0x00000000
_TPM_RIGHTBUTTON = 0x0002
_TPM_BOTTOMALIGN = 0x0020
_TPM_RETURNCMD = 0x0100
_IDI_APPLICATION = 32512
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

# Windows keeps new tray icons inside the overflow ("^") flyout by default and
# never tells the process. A one-time balloon at startup is the only way to
# point the operator at it, so the copy includes where to find the icon.
_TRAY_TIP_SUFFIX = " — click to watch the AI browse"
_BALLOON_TITLE = "WebLens is watching"
_BALLOON_TEXT = (
    "Every navigation, page read, scroll and action appears in the live "
    "activity dashboard. Click the tray icon to open it. Can't see the icon? "
    "Click ^ near the clock and drag WebLens onto the taskbar."
)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", _DWORD),
        ("Data2", _WORD),
        ("Data3", _WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", _DWORD),
        ("hWnd", _HANDLE),
        ("uID", _UINT),
        ("uFlags", _UINT),
        ("uCallbackMessage", _UINT),
        ("hIcon", _HANDLE),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", _DWORD),
        ("dwStateMask", _DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uVersion", _UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", _DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", _HANDLE),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", _UINT),
        ("style", _UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", _HANDLE),
        ("hIcon", _HANDLE),
        ("hCursor", _HANDLE),
        ("hbrBackground", _HANDLE),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", _HANDLE),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", _LONG), ("y", _LONG)]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", _HANDLE),
        ("message", _UINT),
        ("wParam", _WPARAM),
        ("lParam", _LPARAM),
        ("time", _DWORD),
        ("pt", _POINT),
    ]


_MENU_SPEC: tuple[tuple[str, str], ...] = (
    ("Open WebLens live activity", "open"),
    ("Copy dashboard link", "copy"),
    ("Quit WebLens tray", "quit"),
)


def menu_spec() -> list[tuple[str, str]]:
    """Ordered ``(label, command)`` pairs shown in the tray context menu."""
    return list(_MENU_SPEC)


def tray_tooltip(title: str = _TRAY_TITLE) -> str:
    """Hover text that says what the icon does, capped to the Win32 127 chars."""
    return f"{title}{_TRAY_TIP_SUFFIX}"[:127]


def _lens_icon_pixels(size: int = 32) -> tuple[list[list[bool]], tuple[int, int, int]]:
    """A small magnifying-lens glyph so the icon is findable in the tray.

    Returns a boolean pixel map (True = drawn) plus an RGB colour. Drawn
    top-down here; the bitmap bytes are laid out bottom-up, so callers flip.
    """
    ring = size * 0.30  # ring outer radius around the lens centre
    centre = size * 0.44
    thickness = max(2.0, size / 12.0)
    handle_start = size * 0.68
    handle_end = size * 0.92
    pixels: list[list[bool]] = [[False] * size for _ in range(size)]

    def in_ring(x: float, y: float) -> bool:
        d = ((x - centre) ** 2 + (y - centre) ** 2) ** 0.5
        return ring - thickness / 2 <= d <= ring + thickness / 2

    for y in range(size):
        for x in range(size):
            if in_ring(float(x), float(y)):
                pixels[y][x] = True
                continue
            # Handle: a diagonal stroke from the ring edge to the corner.
            t = (float(x) + float(y)) / 2.0
            if handle_start <= t <= handle_end and abs(float(x) - float(y)) <= thickness:
                pixels[y][x] = True
    return pixels, (0x58, 0xA6, 0xFF)  # the dashboard's accent blue


def _make_tray_icon(user32: Any, kernel32: Any) -> Any:
    """Build a coloured lens HICON at runtime; ``None`` means "use the default".

    Pure ctypes: two DIBs (1bpp mask, 32bpp colour) fed to CreateIconIndirect.
    Any failure — including a platform without these exports — returns None so
    the tray still starts with the generic application icon.
    """
    try:
        size = 32
        pixels, (r, g, b) = _lens_icon_pixels(size)
        row_bytes = size // 8  # 1bpp mask rows, DWORD-aligned for 32px
        mask = bytearray(row_bytes * size)
        color = bytearray(4 * size * size)
        for y in range(size):
            src = size - 1 - y  # bottom-up
            for x in range(size):
                if pixels[src][x]:
                    mask[y * row_bytes + x // 8] |= 0x80 >> (x % 8)
                    offset = 4 * (y * size + x)
                    color[offset] = b
                    color[offset + 1] = g
                    color[offset + 2] = r
                    color[offset + 3] = 0xFF
        kernel32.GetModuleHandleW.restype = _HANDLE
        user32.CreateBitmap.restype = _HANDLE
        user32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, _UINT, _UINT, ctypes.c_char_p]
        user32.CreateIconIndirect.restype = _HANDLE
        user32.CreateIconIndirect.argtypes = [ctypes.c_void_p]
        user32.DeleteObject.restype = _BOOL
        user32.DeleteObject.argtypes = [_HANDLE]

        class _ICONINFO(ctypes.Structure):
            _fields_ = [
                ("fIcon", _BOOL),
                ("xHotspot", _DWORD),
                ("yHotspot", _DWORD),
                ("hbmMask", _HANDLE),
                ("hbmColor", _HANDLE),
            ]

        mask_bitmap = user32.CreateBitmap(size, size, 1, 1, bytes(mask))
        color_bitmap = user32.CreateBitmap(size, size, 1, 32, bytes(color))
        if not mask_bitmap or not color_bitmap:
            raise OSError("CreateBitmap failed")
        try:
            info = _ICONINFO()
            info.fIcon = True
            info.xHotspot = size // 2
            info.yHotspot = size // 2
            info.hbmMask = mask_bitmap
            info.hbmColor = color_bitmap
            icon = user32.CreateIconIndirect(ctypes.byref(info))
            return icon or None
        finally:
            user32.DeleteObject(mask_bitmap)
            user32.DeleteObject(color_bitmap)
    except Exception:
        return None


def tray_supported(platform: str = sys.platform) -> bool:
    """True when the native tray icon can be created on this platform."""
    return platform.startswith("win")


def dashboard_url(host: str = "127.0.0.1", port: int = 8765, *, scheme: str = "http") -> str:
    """Build the local dashboard URL, normalising bind-all addresses.

    A server bound to ``0.0.0.0`` or ``::`` is listening on every interface;
    a local browser must connect through loopback, never through the wildcard.
    """
    raw = str(host or "").strip()
    clean_scheme = str(scheme or "http").strip().lower()
    if clean_scheme not in {"http", "https"}:
        clean_scheme = "http"
    port_value: Any = port
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.scheme in {"http", "https"}:
            clean_scheme = parsed.scheme
        if parsed.hostname:
            raw = parsed.hostname
        if parsed.port:
            port_value = parsed.port
    # Normalising a bind address for display, not binding to one.
    if raw in {"", "0.0.0.0", "*"}:  # nosec B104
        raw = "127.0.0.1"
    elif raw in {"::", "[::]"}:
        raw = "::1"
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if any(ch in raw for ch in "/?#@ "):
        raise ValueError("host must be a hostname or IP address, not a URL or path")
    try:
        port_num = int(port_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("port must be an integer between 1 and 65535") from exc
    if not 1 <= port_num <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    host_part = f"[{raw}]" if ":" in raw else raw
    return f"{clean_scheme}://{host_part}:{port_num}/browser"


def _browser_paths(env: Mapping[str, str], platform: str) -> list[str]:
    """Well-known install locations for Chromium-based browsers, in order."""
    paths: list[str] = []
    if platform.startswith("win"):
        roots = [
            env.get("ProgramFiles(x86)", ""),
            env.get("ProgramFiles", ""),
            env.get("LOCALAPPDATA", ""),
        ]
        relatives = (
            ntpath.join("Microsoft", "Edge", "Application", "msedge.exe"),
            ntpath.join("Google", "Chrome", "Application", "chrome.exe"),
        )
        for root in roots:
            if not root:
                continue
            for rel in relatives:
                paths.append(ntpath.join(root, rel))
    elif platform == "darwin":
        paths.extend(
            [
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
        )
    else:
        paths.extend(
            [
                "/usr/bin/microsoft-edge",
                "/usr/bin/google-chrome",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
            ]
        )
    return paths


def _browser_names(platform: str) -> list[str]:
    if platform.startswith("win"):
        return ["msedge", "chrome"]
    if platform == "darwin":
        return ["Google Chrome", "Microsoft Edge"]
    return ["google-chrome", "chromium", "chromium-browser", "microsoft-edge"]


def browser_commands(
    url: str,
    *,
    env: Mapping[str, str] | None = None,
    platform: str = sys.platform,
    exists: Callable[[str], bool] = os.path.exists,
    which: Callable[[str], str | None] = shutil.which,
) -> list[list[str]]:
    """Candidate app-window commands for ``url``, most preferred first.

    Only Chromium-family browsers understand ``--app=`` (a plain window with no
    tabs or address bar), which is what makes the dashboard feel like a small
    desktop companion rather than another browser tab.
    """
    target = str(url or "").strip()
    if not target.startswith(("http://", "https://")):
        raise ValueError("dashboard URL must be an http(s) URL")
    environment: Mapping[str, str] = os.environ if env is None else env
    found: list[str] = []
    for path in _browser_paths(environment, platform):
        if path and path not in found and exists(path):
            found.append(path)
    for name in _browser_names(platform):
        try:
            hit = which(name)
        except Exception:
            hit = None
        if hit and hit not in found:
            found.append(hit)
    return [[path, f"--app={target}", "--no-first-run", "--no-default-browser-check"] for path in found]


def open_dashboard(
    url: str,
    *,
    platform: str = sys.platform,
    env: Mapping[str, str] | None = None,
    exists: Callable[[str], bool] = os.path.exists,
    which: Callable[[str], str | None] = shutil.which,
    popen: Callable[..., Any] | None = None,
    open_url: Callable[[str], bool] | None = None,
) -> str:
    """Open the dashboard and report which mechanism succeeded.

    Returns ``"app-window"`` when Edge/Chrome accepted ``--app=``,
    ``"default-browser"`` when the system browser was used, or
    ``"unavailable"`` when no browser could be reached.
    """
    spawn = subprocess.Popen if popen is None else popen
    fallback = webbrowser.open if open_url is None else open_url
    for command in browser_commands(url, env=env, platform=platform, exists=exists, which=which):
        try:
            spawn(  # noqa: S603 - argv list with a resolved executable path and the local dashboard URL
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return "app-window"
        except (OSError, ValueError):
            continue
    try:
        if fallback(url):
            return "default-browser"
    except Exception:
        pass
    return "unavailable"


def dispatch_command(
    command: str,
    *,
    on_open: Callable[[], Any] | None = None,
    on_copy: Callable[[], Any] | None = None,
    on_quit: Callable[[], Any] | None = None,
) -> bool:
    """Run the callback for a tray menu command. Unknown commands are ignored."""
    callbacks = {"open": on_open, "copy": on_copy, "quit": on_quit}
    callback = callbacks.get(str(command or ""))
    if callback is None:
        return False
    try:
        callback()
    except Exception:
        return False
    return True


def set_clipboard_text(text: str, *, platform: str = sys.platform) -> bool:
    """Copy ``text`` to the Windows clipboard. Returns False elsewhere/failure."""
    if not platform.startswith("win"):
        return False
    try:
        user32: Any = ctypes.windll.user32  # type: ignore[attr-defined]
        kernel32: Any = ctypes.windll.kernel32  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False
    kernel32.GlobalAlloc.restype = _HANDLE
    kernel32.GlobalAlloc.argtypes = [_UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = _HANDLE
    kernel32.GlobalLock.argtypes = [_HANDLE]
    kernel32.GlobalUnlock.argtypes = [_HANDLE]
    kernel32.GlobalFree.argtypes = [_HANDLE]
    user32.OpenClipboard.restype = _BOOL
    user32.OpenClipboard.argtypes = [_HANDLE]
    user32.EmptyClipboard.restype = _BOOL
    user32.CloseClipboard.restype = _BOOL
    user32.SetClipboardData.restype = _HANDLE
    user32.SetClipboardData.argtypes = [_UINT, _HANDLE]
    payload = str(text) + "\x00"
    size = len(payload) * ctypes.sizeof(ctypes.c_wchar)
    handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, size)
    if not handle:
        return False
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        kernel32.GlobalFree(handle)
        return False
    try:
        ctypes.memmove(ptr, ctypes.create_unicode_buffer(payload), size)
    finally:
        kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(handle)
        return False
    ok = False
    try:
        user32.EmptyClipboard()
        ok = bool(user32.SetClipboardData(_CF_UNICODETEXT, handle))
    finally:
        user32.CloseClipboard()
    if not ok:
        kernel32.GlobalFree(handle)
    return ok


class TrayHandle:
    """Handle to a running tray-icon thread."""

    def __init__(self, stop_fn: Callable[[], None], thread: threading.Thread) -> None:
        self._stop_fn = stop_fn
        self.thread = thread
        self._stopped = False
        self._lock = threading.Lock()

    def stop(self) -> None:
        """Ask the tray thread to remove the icon and exit (idempotent)."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        try:
            self._stop_fn()
        except Exception:
            pass

    def wait(self, timeout: float | None = None) -> bool:
        """Join the tray thread; True when it has exited."""
        self.thread.join(timeout)
        return not self.thread.is_alive()

    @property
    def alive(self) -> bool:
        return self.thread.is_alive()


class _WindowsTray:
    """One hidden Win32 window that owns the notification-area icon."""

    def __init__(self, url: str, *, title: str = _TRAY_TITLE, on_quit: Callable[[], Any] | None = None) -> None:
        self._url = url
        self._title = (title or _TRAY_TITLE)[:120]
        self._on_quit = on_quit
        self._hwnd: Any = None
        self._icon_added = False
        self._wndproc_ref: Any = None
        self._nid: _NOTIFYICONDATAW | None = None
        self._taskbar_created_msg: int | None = None
        self._ready = threading.Event()
        self._error = ""
        self._user32: Any = None
        self._kernel32: Any = None
        self._shell32: Any = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> TrayHandle:
        thread = threading.Thread(target=self._run, name="weblens-tray", daemon=True)
        thread.start()
        self._ready.wait(timeout=5.0)
        if self._error:
            thread.join(timeout=1.0)
            raise RuntimeError(f"could not start the tray icon: {self._error}")
        if not thread.is_alive():
            raise RuntimeError("the tray icon thread exited unexpectedly")
        return TrayHandle(self.stop, thread)

    def stop(self) -> None:
        hwnd = self._hwnd
        user32 = self._user32
        if not hwnd or user32 is None:
            return
        try:
            user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        except Exception:
            pass

    def _run(self) -> None:
        try:
            self._create()
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            self._ready.set()
            return
        self._ready.set()
        try:
            self._loop()
        except Exception as exc:
            self._error = self._error or f"{type(exc).__name__}: {exc}"
        finally:
            self._cleanup()

    # -- win32 -------------------------------------------------------------

    def _load_api(self) -> None:
        user32: Any = ctypes.windll.user32  # type: ignore[attr-defined]
        kernel32: Any = ctypes.windll.kernel32  # type: ignore[attr-defined]
        shell32: Any = ctypes.windll.shell32  # type: ignore[attr-defined]
        kernel32.GetModuleHandleW.restype = _HANDLE
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetLastError.restype = _DWORD
        user32.DefWindowProcW.restype = _LRESULT
        user32.DefWindowProcW.argtypes = [_HANDLE, _UINT, _WPARAM, _LPARAM]
        user32.RegisterClassExW.restype = ctypes.c_uint16
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        user32.CreateWindowExW.restype = _HANDLE
        user32.CreateWindowExW.argtypes = [
            _DWORD,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            _DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            _HANDLE,
            _HANDLE,
            _HANDLE,
            _HANDLE,
        ]
        user32.DestroyWindow.restype = _BOOL
        user32.DestroyWindow.argtypes = [_HANDLE]
        user32.LoadIconW.restype = _HANDLE
        user32.LoadIconW.argtypes = [_HANDLE, _HANDLE]
        user32.CreatePopupMenu.restype = _HANDLE
        user32.AppendMenuW.restype = _BOOL
        user32.AppendMenuW.argtypes = [_HANDLE, _UINT, ctypes.c_size_t, ctypes.c_wchar_p]
        user32.TrackPopupMenu.restype = _BOOL
        user32.TrackPopupMenu.argtypes = [
            _HANDLE,
            _UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            _HANDLE,
            _HANDLE,
        ]
        user32.DestroyMenu.restype = _BOOL
        user32.DestroyMenu.argtypes = [_HANDLE]
        user32.GetCursorPos.restype = _BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        user32.SetForegroundWindow.restype = _BOOL
        user32.SetForegroundWindow.argtypes = [_HANDLE]
        user32.PostMessageW.restype = _BOOL
        user32.PostMessageW.argtypes = [_HANDLE, _UINT, _WPARAM, _LPARAM]
        user32.PostQuitMessage.restype = None
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.GetMessageW.restype = ctypes.c_int
        user32.GetMessageW.argtypes = [ctypes.POINTER(_MSG), _HANDLE, _UINT, _UINT]
        user32.TranslateMessage.restype = _BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        user32.DispatchMessageW.restype = _LRESULT
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        try:
            # Explorer broadcasts this registered message when the taskbar is
            # (re)created; the icon must be re-added or it disappears until
            # the next server restart. Optional: a hostile test double without
            # the export must not break startup.
            user32.RegisterWindowMessageW.restype = _UINT
            user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
        except AttributeError:
            pass
        shell32.Shell_NotifyIconW.restype = _BOOL
        shell32.Shell_NotifyIconW.argtypes = [_DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        self._user32 = user32
        self._kernel32 = kernel32
        self._shell32 = shell32

    def _create(self) -> None:
        self._load_api()
        user32 = self._user32
        kernel32 = self._kernel32
        self._wndproc_ref = _WNDPROC(self._wndproc)
        instance = kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = instance
        wc.lpszClassName = _TRAY_CLASS
        try:
            user32.RegisterWindowMessageW  # noqa: B018 - presence probe
            self._taskbar_created_msg = int(user32.RegisterWindowMessageW("TaskbarCreated")) or None
        except Exception:
            self._taskbar_created_msg = None
        icon = _make_tray_icon(user32, kernel32)
        if icon is None:
            icon = user32.LoadIconW(None, _IDI_APPLICATION)
        wc.hIcon = icon
        wc.hIconSm = icon
        user32.RegisterClassExW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(
            0,
            _TRAY_CLASS,
            self._title,
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            instance,
            None,
        )
        if not hwnd:
            raise OSError(f"CreateWindowExW failed (error {kernel32.GetLastError()})")
        self._hwnd = hwnd
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = _TRAY_ICON_ID
        # _NIF_INFO makes Windows show the one-time balloon above, which is the
        # only affordance that tells the operator the icon exists at all (new
        # icons start inside the hidden overflow flyout on Windows 11).
        nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP | _NIF_INFO
        nid.uCallbackMessage = _WM_TRAY_ICON
        nid.hIcon = icon
        nid.szTip = tray_tooltip(self._title)
        nid.szInfoTitle = _BALLOON_TITLE
        nid.szInfo = _BALLOON_TEXT
        nid.dwInfoFlags = _NIIF_INFO
        if not self._shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid)):
            error = int(kernel32.GetLastError())
            user32.DestroyWindow(hwnd)
            self._hwnd = None
            message = f"Shell_NotifyIconW failed to add the tray icon (error {error})"
            if error == 5:
                message += (
                    ": access denied by the desktop shell "
                    "(a sandboxed or lower-integrity process cannot add tray icons)"
                )
            raise OSError(message)
        self._nid = nid
        self._icon_added = True

    def _loop(self) -> None:
        user32 = self._user32
        msg = _MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _cleanup(self) -> None:
        self._remove_icon()
        self._hwnd = None

    def _remove_icon(self) -> None:
        nid = self._nid
        shell32 = self._shell32
        if nid is None or shell32 is None or not self._icon_added:
            return
        try:
            shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
        self._icon_added = False

    def _wndproc(self, hwnd: Any, msg: int, wparam: Any, lparam: Any) -> int:
        try:
            user32 = self._user32
            if self._taskbar_created_msg is not None and msg == self._taskbar_created_msg:
                # Explorer restarted (or the taskbar was recreated): re-add the
                # icon or it silently disappears until the next launch.
                if self._icon_added and self._nid is not None:
                    try:
                        self._shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(self._nid))
                    except Exception:
                        pass
                return 0
            if msg == _WM_TRAY_ICON:
                event = int(lparam) & 0xFFFF
                if event == _WM_LBUTTONUP:
                    self._invoke("open")
                elif event in (_WM_RBUTTONUP, _WM_CONTEXTMENU):
                    self._show_menu(hwnd)
                return 0
            if msg == _WM_COMMAND:
                chosen = int(wparam) & 0xFFFF
                if 1 <= chosen <= len(_MENU_SPEC):
                    self._invoke(_MENU_SPEC[chosen - 1][1])
                return 0
            if msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                self._remove_icon()
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))
        except Exception:
            return 0

    def _show_menu(self, hwnd: Any) -> None:
        user32 = self._user32
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            for index, (label, _command) in enumerate(_MENU_SPEC, start=1):
                user32.AppendMenuW(menu, _MF_STRING, index, label)
            point = _POINT()
            user32.GetCursorPos(ctypes.byref(point))
            user32.SetForegroundWindow(hwnd)
            chosen = user32.TrackPopupMenu(
                menu,
                _TPM_RIGHTBUTTON | _TPM_BOTTOMALIGN | _TPM_RETURNCMD,
                point.x,
                point.y,
                0,
                hwnd,
                None,
            )
            if chosen and 1 <= int(chosen) <= len(_MENU_SPEC):
                self._invoke(_MENU_SPEC[int(chosen) - 1][1])
        finally:
            user32.DestroyMenu(menu)

    def _invoke(self, command: str) -> None:
        if command == "open":
            threading.Thread(target=self._open_safe, name="weblens-tray-open", daemon=True).start()
        elif command == "copy":
            set_clipboard_text(self._url)
        elif command == "quit":

            def _quit() -> None:
                callback = self._on_quit
                if callback is not None:
                    try:
                        callback()
                    except Exception:
                        pass
                self.stop()

            threading.Thread(target=_quit, name="weblens-tray-quit", daemon=True).start()

    def _open_safe(self) -> None:
        try:
            open_dashboard(self._url)
        except Exception:
            pass


def start_tray(
    url: str,
    *,
    title: str = _TRAY_TITLE,
    on_quit: Callable[[], Any] | None = None,
    platform: str = sys.platform,
) -> TrayHandle:
    """Start the notification-area icon for ``url`` and return its handle.

    Raises ``RuntimeError`` on platforms without the Win32 tray API, or when
    the icon could not be created (for example in a session with no shell).
    """
    if not tray_supported(platform):
        raise RuntimeError("the WebLens tray icon is only supported on Windows")
    target = str(url or "").strip()
    if not target.startswith(("http://", "https://")):
        raise ValueError("dashboard URL must be an http(s) URL")
    return _WindowsTray(target, title=title, on_quit=on_quit).start()
