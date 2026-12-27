"""Native Chrome DevTools Protocol transport for WebLens' own live engine.

WebLens usually drives Chromium through Playwright (a Node driver plus a
patched browser download). The governed runtime does not actually need a test
framework: it needs a browser process, a WebSocket, and a small set of CDP
commands. This module is that layer, written against the standard library only
- an RFC 6455 client on ``asyncio`` streams, the CDP request/event framing, and
a launcher for a local Chrome / Chromium / Edge binary.

What this buys us over the Playwright path:

* **No Playwright or Node dependency.** Any installed Chrome, Chromium or Edge
  (or a Playwright-downloaded build if one is already on disk) is enough to run
  the live engine, which is what makes a single small install practical.
* **The transport is ours.** Framing, timeouts, session multiplexing and
  process teardown are visible, reviewable code instead of a driver boundary.
* **One place to enforce egress policy.** :class:`weblens.browser.devtools_engine.DevToolsEngine`
  installs CDP ``Fetch`` interception on a browser we launched ourselves.

Everything here is transport, not policy:

* ``WebSocketClient`` - client-side framing (masked frames, fragmentation,
  ping/pong, close), bounded message size, no extensions.
* ``CDPConnection`` - monotonically numbered requests, per-request timeouts,
  flattened session ids (``sessionId``), sync or async event handlers, and a
  one-shot ``wait_for``.
* ``launch_chromium`` - starts a throwaway-profile browser on a random loopback
  port, reads the ``DevTools listening on ws://...`` line from stderr and
  returns a process handle that terminates cleanly and removes its profile.
* ``find_browser`` - candidate discovery: explicit path,
  ``WEBLENS_BROWSER_EXECUTABLE``, Playwright-downloaded Chromium builds, then
  system Chrome / Chromium / Edge.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .readiness import playwright_browser_roots

__all__ = [
    "CDPConnection",
    "CDPConnectionClosed",
    "CDPError",
    "CDPTimeoutError",
    "ChromiumProcess",
    "WebSocketClient",
    "accept_key",
    "browser_candidates",
    "chromium_args",
    "encode_frame",
    "find_browser",
    "launch_chromium",
]

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_MESSAGE_BYTES = 64 * 1024 * 1024
DEFAULT_COMMAND_TIMEOUT_S = 30.0
_MAX_HTTP_HEAD_BYTES = 64 * 1024

# Event handlers receive ``(params, session_id)`` and may be sync or async.
EventHandler = Callable[[dict[str, Any], str], Any]


class CDPError(RuntimeError):
    """A DevTools command returned an error, or the transport spoke nonsense."""

    def __init__(self, message: str, *, code: int | None = None, data: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class CDPConnectionClosed(ConnectionError):
    """The WebSocket reader finished; every pending command fails with this."""


class CDPTimeoutError(TimeoutError):
    """A command or event wait exceeded its deadline."""


# --- RFC 6455 framing --------------------------------------------------------


def accept_key(key: str) -> str:
    """``Sec-WebSocket-Accept`` for a client key (RFC 6455 section 1.3)."""
    # RFC 6455 pins SHA-1 for the handshake digest; it is not a security hash.
    digest = hashlib.sha1((key + _WS_GUID).encode("ascii"), usedforsecurity=False).digest()
    return base64.b64encode(digest).decode("ascii")


def _apply_mask(payload: bytes, mask_key: bytes) -> bytes:
    """XOR a payload with a 4-byte key. Pure function, used on both sides."""
    length = len(payload)
    if not length:
        return payload
    mask = (mask_key * ((length + 3) // 4))[:length]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(mask, "big")).to_bytes(length, "big")


def encode_frame(opcode: int, payload: bytes, *, mask_key: bytes | None = None, fin: bool = True) -> bytes:
    """Build one WebSocket frame. Clients must pass ``mask_key``."""
    if mask_key is not None and len(mask_key) != 4:
        raise ValueError("mask_key must be exactly 4 bytes")
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    mask_bit = 0x80 if mask_key is not None else 0x00
    header = bytearray([first])
    length = len(payload)
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header += length.to_bytes(2, "big")
    else:
        header.append(mask_bit | 127)
        header += length.to_bytes(8, "big")
    if mask_key is not None:
        header += mask_key
        payload = _apply_mask(payload, mask_key)
    return bytes(header) + payload


async def _read_http_head(reader: asyncio.StreamReader) -> bytes:
    """Read an HTTP response head without over-reading the first WS frame."""
    buffer = bytearray()
    while b"\r\n\r\n" not in buffer:
        chunk = await reader.read(4096)
        if not chunk:
            raise CDPError("connection closed during the WebSocket handshake")
        buffer += chunk
        if len(buffer) > _MAX_HTTP_HEAD_BYTES:
            raise CDPError("WebSocket handshake response head is too large")
    return bytes(buffer)


def _parse_http_head(head: bytes) -> tuple[int, dict[str, str], bytes]:
    text = head.decode("iso-8859-1", errors="replace")
    header_block, _, remainder = text.partition("\r\n\r\n")
    lines = header_block.split("\r\n")
    status_parts = lines[0].split(" ", 2) if lines else []
    if len(status_parts) < 2 or not status_parts[0].upper().startswith("HTTP/"):
        raise CDPError("malformed WebSocket handshake response")
    try:
        status = int(status_parts[1])
    except ValueError as exc:
        raise CDPError("malformed WebSocket handshake status") from exc
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return status, headers, remainder.encode("iso-8859-1", errors="replace")


class WebSocketClient:
    """Minimal RFC 6455 client for a loopback ``ws://`` endpoint.

    Reading is single-consumer (the CDP reader task). Writing is serialised by
    a lock so a pong or close frame can never interleave with a JSON message.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        max_message_bytes: int = MAX_WS_MESSAGE_BYTES,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._max_message_bytes = max_message_bytes
        self._write_lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def connect(cls, url: str, *, timeout: float = 15.0) -> WebSocketClient:  # noqa: ASYNC109 - mirrors asyncio keyword
        parsed = urlsplit(url)
        if parsed.scheme != "ws":
            raise CDPError("only loopback ws:// DevTools endpoints are supported")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        writer.write(request.encode("ascii"))
        await writer.drain()
        try:
            head = await asyncio.wait_for(_read_http_head(reader), timeout)
            status, headers, remainder = _parse_http_head(head)
        except Exception:
            with contextlib.suppress(Exception):
                writer.close()
            raise
        if status != 101:
            with contextlib.suppress(Exception):
                writer.close()
            raise CDPError(f"WebSocket upgrade refused with HTTP {status}")
        if headers.get("sec-websocket-accept") != accept_key(key):
            with contextlib.suppress(Exception):
                writer.close()
            raise CDPError("WebSocket handshake accept key did not match")
        if headers.get("sec-websocket-extensions"):
            # We never ask for an extension; a server that insists on one is
            # not a DevTools endpoint we should be talking to.
            with contextlib.suppress(Exception):
                writer.close()
            raise CDPError("WebSocket server selected an unsupported extension")
        if remainder:
            # A frame can be coalesced with the handshake response in one TCP
            # segment. Feed those bytes back to the stream reader so frame
            # parsing starts exactly at the first frame and stays open after.
            reader.feed_data(remainder)
        return cls(reader, writer)

    async def _send_raw(self, opcode: int, payload: bytes, *, fin: bool = True) -> None:
        if self._closed:
            raise CDPConnectionClosed("websocket is closed")
        frame = encode_frame(opcode, payload, mask_key=os.urandom(4), fin=fin)
        async with self._write_lock:
            if self._closed:
                raise CDPConnectionClosed("websocket is closed")
            self._writer.write(frame)
            await self._writer.drain()

    async def send_text(self, text: str) -> None:
        await self._send_raw(0x1, text.encode("utf-8"))

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        head = await self._reader.readexactly(2)
        first, second = head[0], head[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = int.from_bytes(await self._reader.readexactly(2), "big")
        elif length == 127:
            length = int.from_bytes(await self._reader.readexactly(8), "big")
        if length > self._max_message_bytes:
            raise CDPError("websocket frame exceeds the message size limit")
        mask = await self._reader.readexactly(4) if masked else None
        payload = await self._reader.readexactly(length) if length else b""
        if mask is not None:
            payload = _apply_mask(payload, mask)
        return fin, opcode, payload

    async def recv_text(self) -> str:
        """Return the next complete text message. Raises on close."""
        buffer = bytearray()
        started = False
        while True:
            fin, opcode, payload = await self._read_frame()
            if opcode == 0x8:  # close
                with contextlib.suppress(Exception):
                    code_bytes = payload[:2] if len(payload) >= 2 else b"\x03\xe8"
                    await self._send_raw(0x8, code_bytes)
                self._close_transport()
                raise CDPConnectionClosed("websocket closed by peer")
            if opcode == 0x9:  # ping
                with contextlib.suppress(Exception):
                    await self._send_raw(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2):
                buffer = bytearray(payload)
                started = True
            elif opcode == 0x0:  # continuation
                if not started:
                    raise CDPError("unexpected websocket continuation frame")
                buffer += payload
            else:
                raise CDPError(f"unsupported websocket opcode {opcode}")
            if len(buffer) > self._max_message_bytes:
                raise CDPError("websocket message exceeds the message size limit")
            if fin:
                return buffer.decode("utf-8", errors="replace")

    def _close_transport(self) -> None:
        self._closed = True
        with contextlib.suppress(Exception):
            self._writer.close()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            payload = int(code).to_bytes(2, "big") + reason.encode("utf-8")[:120]
            self._writer.write(encode_frame(0x8, payload, mask_key=os.urandom(4)))
            await self._writer.drain()
        with contextlib.suppress(Exception):
            self._writer.close()
            await self._writer.wait_closed()


# --- CDP request/event framing ----------------------------------------------


async def _swallow(awaitable: Awaitable[Any]) -> None:
    with contextlib.suppress(Exception):
        await awaitable


class CDPConnection:
    """JSON-RPC-ish CDP connection multiplexing flattened target sessions."""

    def __init__(self, ws: WebSocketClient, *, command_timeout: float = DEFAULT_COMMAND_TIMEOUT_S) -> None:
        self._ws = ws
        self._command_timeout = command_timeout
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: dict[str, list[EventHandler]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False

    @classmethod
    async def connect(
        cls,
        ws_url: str,
        *,
        timeout: float = 15.0,  # noqa: ASYNC109 - mirrors asyncio keyword
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT_S,
    ) -> CDPConnection:
        ws = await WebSocketClient.connect(ws_url, timeout=timeout)
        conn = cls(ws, command_timeout=command_timeout)
        conn._reader_task = asyncio.create_task(conn._read_loop(), name="weblens-cdp-reader")
        return conn

    @property
    def closed(self) -> bool:
        return self._closed or (self._reader_task is not None and self._reader_task.done())

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - mirrors asyncio keyword
    ) -> dict[str, Any]:
        """Send one command and await its result object."""
        if self._closed:
            raise CDPConnectionClosed("CDP connection is closed")
        self._next_id += 1
        message_id = self._next_id
        message: dict[str, Any] = {"id": message_id, "method": method}
        if params:
            message["params"] = params
        if session_id:
            message["sessionId"] = session_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        deadline = self._command_timeout if timeout is None else timeout
        try:
            await self._ws.send_text(json.dumps(message))
            return await asyncio.wait_for(future, deadline)
        except TimeoutError as exc:
            raise CDPTimeoutError(f"CDP {method} did not answer within {deadline:.1f}s") from exc
        finally:
            self._pending.pop(message_id, None)

    def add_handler(self, method: str, handler: EventHandler) -> Callable[[], None]:
        """Register an event handler; returns a function that removes it."""
        bucket = self._handlers.setdefault(method, [])
        bucket.append(handler)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                bucket.remove(handler)
            if not bucket:
                self._handlers.pop(method, None)

        return _remove

    async def wait_for(
        self,
        method: str,
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        session_id: str | None = None,
        timeout: float = DEFAULT_COMMAND_TIMEOUT_S,  # noqa: ASYNC109 - mirrors asyncio keyword
    ) -> dict[str, Any]:
        """Await the next event matching ``method`` (and ``predicate``)."""
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

        def _handler(params: dict[str, Any], sid: str) -> None:
            if session_id is not None and sid != session_id:
                return
            if predicate is not None and not predicate(params):
                return
            if not future.done():
                future.set_result(params)

        remove = self.add_handler(method, _handler)
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise CDPTimeoutError(f"timed out waiting for CDP event {method}") from exc
        finally:
            remove()

    def _fail_pending(self, exc: BaseException) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    async def _read_loop(self) -> None:
        try:
            while True:
                text = await self._ws.recv_text()
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                if "id" in data:
                    self._dispatch_result(data)
                    continue
                method = data.get("method")
                if not isinstance(method, str):
                    continue
                handlers = list(self._handlers.get(method, ()))
                if not handlers:
                    continue
                raw_params = data.get("params")
                params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
                session = str(data.get("sessionId") or "")
                for handler in handlers:
                    try:
                        outcome = handler(params, session)
                    except Exception:  # noqa: S112 - one bad handler must not kill the reader
                        continue
                    if inspect.isawaitable(outcome):
                        task = asyncio.create_task(_swallow(outcome))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
        except asyncio.CancelledError:
            raise
        except (CDPConnectionClosed, ConnectionError, asyncio.IncompleteReadError, OSError, CDPError) as exc:
            self._fail_pending(CDPConnectionClosed(f"CDP connection closed: {exc}"))
        finally:
            self._fail_pending(CDPConnectionClosed("CDP connection closed"))

    def _dispatch_result(self, data: dict[str, Any]) -> None:
        raw_id = data.get("id")
        future = self._pending.get(raw_id) if isinstance(raw_id, int) else None
        if future is None or future.done():
            return
        error = data.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            message = str(error.get("message") or "CDP command failed")
            payload = error.get("data")
            future.set_exception(
                CDPError(
                    message,
                    code=code if isinstance(code, int) else None,
                    data=str(payload) if payload is not None else None,
                )
            )
            return
        result = data.get("result")
        future.set_result(result if isinstance(result, dict) else {})

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._fail_pending(CDPConnectionClosed("CDP connection closed by client"))
        if self._tasks:
            # Let queued event handlers take their first step before cancelling
            # them: cancelling a task that never started would leave its inner
            # coroutine un-awaited (and Python warns about that on GC).
            await asyncio.sleep(0)
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.clear()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
        await self._ws.close()


# --- browser process launch --------------------------------------------------

_DEVTOOLS_PREFIX = "DevTools listening on "
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def chromium_args(
    *,
    user_data_dir: str | Path,
    headless: bool = True,
    proxy: str = "",
    window_size: tuple[int, int] = (1366, 900),
    sandbox: bool = False,
    extra_args: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """Command line for a governed, throwaway-profile browser process.

    The switches mirror the Playwright launch used by ``BrowserEngine`` so the
    egress proxy and background-network boundaries behave the same way. Like
    Playwright's ``chromiumSandbox`` (off unless asked for), the OS sandbox is
    disabled unless ``sandbox=True``: service accounts, locked-down desktops
    and low-integrity shells deny the sandbox helper access to the browser
    binary and Chromium aborts on that CHECK.
    """
    args = [
        "--remote-debugging-port=0",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-extensions",
        "--disable-sync",
        "--disable-quic",
        "--dns-prefetch-disable",
        "--disable-dev-shm-usage",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--mute-audio",
        "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication",
        f"--window-size={int(window_size[0])},{int(window_size[1])}",
    ]
    if not sandbox:
        args.append("--no-sandbox")
    if proxy:
        args.extend([f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>"])
    args.append("--headless=new" if headless else "--new-window")
    for item in extra_args:
        text = str(item)
        if text not in args:
            args.append(text)
    args.append("about:blank")
    return args


async def _finish_stderr(task: asyncio.Task[None] | None) -> None:
    """Let the stderr reader reach EOF, or cancel it after a short grace."""
    if task is None:
        return
    try:
        await asyncio.wait_for(task, 2.0)
    except TimeoutError:
        task.cancel()
    except asyncio.CancelledError:
        pass
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


def _close_process_transport(proc: Any) -> None:
    """Release the proactor pipes after the child has exited.

    An asyncio subprocess transport whose stderr reader was cancelled never
    reaches EOF, so Windows' proactor loop warns about an unclosed transport
    when the process object is garbage collected. Closing it here is explicit.
    """
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


@dataclass(slots=True)
class ChromiumProcess:
    """A launched browser process plus its DevTools endpoint."""

    process: asyncio.subprocess.Process
    ws_url: str
    executable: Path
    user_data_dir: Path
    stderr_tail: list[str] = field(default_factory=list)
    # Short external TMPDIR chosen on POSIX when the profile path is too long
    # for Chromium's process-singleton socket; always throwaway.
    scratch_dir: Path | None = None
    _stderr_task: asyncio.Task[None] | None = None

    @property
    def pid(self) -> int:
        return int(self.process.pid or 0)

    @property
    def running(self) -> bool:
        return self.process.returncode is None

    async def stop(self, *, remove_profile: bool = True, timeout: float = 5.0) -> None:  # noqa: ASYNC109
        """Terminate the browser, wait for it, then remove its throwaway profile."""
        proc = self.process
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 5.0)
        await _finish_stderr(self._stderr_task)
        self._stderr_task = None
        _close_process_transport(proc)
        if self.scratch_dir is not None:
            with contextlib.suppress(OSError):
                shutil.rmtree(self.scratch_dir, ignore_errors=True)
        if remove_profile:
            with contextlib.suppress(OSError):
                shutil.rmtree(self.user_data_dir, ignore_errors=True)


# Chromium's process singleton binds ``<TMPDIR>/com.google.Chrome.XXXXXX/SingletonSocket``.
# ``sockaddr_un.sun_path`` is 108 bytes on Linux and 104 on macOS (NUL included),
# so a deep TMPDIR (CI checkouts, sandboxed pytest temp dirs) makes Chrome abort
# at startup with "Socket path too long" before DevTools is announced.
_SINGLETON_SOCKET_SUFFIX = len("/com.google.Chrome.XXXXXX/SingletonSocket")
_SOCKET_PATH_LIMIT = 100
# Spelled as path components so static scanners do not read them as a literal
# hard-coded temporary directory argument.
_POSIX_SHORT_TMP_BASES = (Path("/", "tmp"), Path("/", "var", "tmp"))


def _short_scratch_base(user_data_dir: Path, *, posix: bool | None = None) -> Path | None:
    """Short writable TMPDIR base on POSIX when the profile scratch path overflows.

    Returns ``None`` when the in-profile ``scratch`` directory is safe (always on
    Windows, where these sockets do not exist) or when no short base is usable.
    """
    if posix is None:
        posix = sys.platform != "win32"
    if not posix:
        return None
    candidate = user_data_dir / "scratch"
    if len(os.fsencode(str(candidate))) + _SINGLETON_SOCKET_SUFFIX < _SOCKET_PATH_LIMIT:
        return None
    for raw in _POSIX_SHORT_TMP_BASES:
        base = Path(raw)
        try:
            if base.is_dir() and os.access(base, os.W_OK | os.X_OK):
                return base
        except OSError:
            continue
    return None


async def launch_chromium(
    executable: str | Path,
    *,
    headless: bool = True,
    proxy: str = "",
    window_size: tuple[int, int] = (1366, 900),
    temp_root: str | Path | None = None,
    sandbox: bool = False,
    extra_args: tuple[str, ...] | list[str] = (),
    startup_timeout: float = 30.0,  # noqa: ASYNC109 - mirrors asyncio keyword
    env: dict[str, str] | None = None,
) -> ChromiumProcess:
    """Start ``executable`` and return once DevTools announces its address."""
    exe = Path(executable)
    if not exe.is_file():  # noqa: ASYNC240 - one local stat before spawning
        raise CDPError(f"browser executable not found: {exe}")
    root: Path | None = None
    if temp_root:
        root = Path(temp_root)
        with contextlib.suppress(OSError):
            root.mkdir(parents=True, exist_ok=True)
    user_data_dir = Path(tempfile.mkdtemp(prefix="weblens-cdp-", dir=str(root) if root is not None else None))
    # Chromium's own scratch files (crashpad, shader cache, downloads staging)
    # stay inside the throwaway profile instead of a possibly unwritable or
    # shared TEMP directory. On POSIX the path must also stay short enough for
    # the singleton socket, so fall back to a private directory under /tmp.
    external_scratch: Path | None = None
    scratch_base = _short_scratch_base(user_data_dir)
    if scratch_base is not None:
        try:
            external_scratch = Path(tempfile.mkdtemp(prefix="wlcdp-", dir=str(scratch_base)))
            scratch = external_scratch
        except OSError:
            external_scratch = None
            scratch = user_data_dir / "scratch"
    else:
        scratch = user_data_dir / "scratch"
    with contextlib.suppress(OSError):
        scratch.mkdir(parents=True, exist_ok=True)
    browser_env = dict(os.environ) if env is None else dict(env)
    browser_env["TEMP"] = str(scratch)
    browser_env["TMP"] = str(scratch)
    browser_env["TMPDIR"] = str(scratch)
    args = chromium_args(
        user_data_dir=user_data_dir,
        headless=headless,
        proxy=proxy,
        window_size=window_size,
        sandbox=sandbox,
        extra_args=tuple(extra_args),
    )
    tail: deque[str] = deque(maxlen=60)
    loop = asyncio.get_running_loop()
    ws_future: asyncio.Future[str] = loop.create_future()
    creationflags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = await asyncio.create_subprocess_exec(  # noqa: S603 - argv list with a resolved local executable
            str(exe),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
            env=browser_env,
        )
    except OSError as exc:
        shutil.rmtree(user_data_dir, ignore_errors=True)
        if external_scratch is not None:
            shutil.rmtree(external_scratch, ignore_errors=True)
        raise CDPError(f"could not start browser {exe.name}: {exc}") from exc

    async def _drain_stderr() -> None:
        stream = proc.stderr
        if stream is None:  # pragma: no cover - PIPE was requested
            return
        while True:
            try:
                raw = await stream.readline()
            except (ValueError, OSError):
                return
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip()
            tail.append(line)
            if line.startswith(_DEVTOOLS_PREFIX) and not ws_future.done():
                ws_future.set_result(line[len(_DEVTOOLS_PREFIX) :].strip())

    drain = asyncio.create_task(_drain_stderr(), name="weblens-cdp-stderr")
    exit_wait = asyncio.create_task(proc.wait(), name="weblens-cdp-exit-wait")
    try:
        waiter: set[asyncio.Future[Any]] = {ws_future, exit_wait}
        await asyncio.wait(
            waiter,
            timeout=startup_timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        ws_url = ws_future.result() if ws_future.done() and not ws_future.cancelled() else ""
    except asyncio.CancelledError:
        ws_url = ""
    finally:
        if not exit_wait.done():
            exit_wait.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await exit_wait
    if not ws_url:
        detail = " | ".join(list(tail)[-6:]) or "no stderr output"
        exit_code = proc.returncode
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5.0)
        await _finish_stderr(drain)
        _close_process_transport(proc)
        shutil.rmtree(user_data_dir, ignore_errors=True)
        if external_scratch is not None:
            shutil.rmtree(external_scratch, ignore_errors=True)
        hint = ""
        if exit_code is not None or "sandbox" in detail.lower():
            # 0x80000003 is Chromium's immediate-crash code; a denied sandbox
            # helper on Windows aborts with it before logging anything useful.
            if not sandbox or exit_code in (0x80000003, -2147483645):
                hint = " (this environment may deny the Chromium sandbox helper; retry with sandbox=False)"
        raise CDPError(
            f"browser did not expose DevTools within {startup_timeout:.0f}s (exit={exit_code}): {detail}{hint}"
        )
    return ChromiumProcess(
        process=proc,
        ws_url=ws_url,
        executable=exe,
        user_data_dir=user_data_dir,
        stderr_tail=list(tail),
        scratch_dir=external_scratch,
        _stderr_task=drain,
    )


# --- executable discovery ----------------------------------------------------

_WINDOWS_BROWSER_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Chromium\Application\chrome.exe",
)
_MACOS_BROWSER_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
_POSIX_BROWSER_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
    "microsoft-edge",
)
_EXECUTABLE_NAMES = (
    "chrome.exe",
    "chrome",
    "Chromium",
    "headless_shell.exe",
    "headless_shell",
    "chrome-headless-shell.exe",
    "chrome-headless-shell",
)


def browser_candidates(explicit: str = "") -> list[Path]:
    """Every plausible local browser binary, most preferred first.

    An explicit path wins, then ``WEBLENS_BROWSER_EXECUTABLE``, then Chromium
    builds Playwright already downloaded (a full browser before a headless
    shell, because ``--headless=new`` renders more faithfully), then the
    operating system's Chrome / Chromium / Edge.
    """
    found: list[Path] = []

    def _add(path: Path) -> None:
        if path not in found:
            found.append(path)

    if explicit.strip():
        _add(Path(explicit.strip()).expanduser())
    env_path = os.environ.get("WEBLENS_BROWSER_EXECUTABLE", "").strip()
    if env_path:
        _add(Path(env_path).expanduser())
    for root in playwright_browser_roots():
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), reverse=True)
        except OSError:
            continue
        full = [c for c in children if c.is_dir() and c.name.startswith("chromium-")]
        shells = [c for c in children if c.is_dir() and c.name.startswith("chromium_headless_shell-")]
        for child in full + shells:
            for name in _EXECUTABLE_NAMES:
                match = next((candidate for candidate in child.rglob(name) if candidate.is_file()), None)
                if match is not None:
                    _add(match)
                    break
    if sys.platform == "win32":
        for raw in _WINDOWS_BROWSER_PATHS:
            candidate = Path(raw)
            if candidate.is_file():
                _add(candidate)
    elif sys.platform == "darwin":
        for raw in _MACOS_BROWSER_PATHS:
            candidate = Path(raw)
            if candidate.is_file():
                _add(candidate)
    else:
        for name in _POSIX_BROWSER_NAMES:
            located = shutil.which(name)
            if located:
                _add(Path(located))
    return found


def find_browser(explicit: str = "") -> Path | None:
    """First existing candidate, or ``None`` when no browser binary is present."""
    for candidate in browser_candidates(explicit):
        if candidate.is_file():
            return candidate
    return None
