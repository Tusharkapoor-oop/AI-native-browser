"""Deterministic tests for WebLens' stdlib DevTools transport.

No browser and no network: an in-process ``asyncio`` server speaks the
RFC 6455 handshake and DevTools JSON-RPC back to :mod:`weblens.browser.devtools`.
The live engine tests live in ``test_browser_devtools_engine.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from weblens.browser import devtools, readiness
from weblens.browser.devtools import (
    CDPConnection,
    CDPConnectionClosed,
    CDPError,
    CDPTimeoutError,
    WebSocketClient,
    _apply_mask,
    _parse_http_head,
    accept_key,
    browser_candidates,
    chromium_args,
    encode_frame,
    find_browser,
    launch_chromium,
)

# --- helpers -----------------------------------------------------------------


async def _read_client_frame(reader: asyncio.StreamReader) -> tuple[bool, int, bool, bytes]:
    head = await reader.readexactly(2)
    fin = bool(head[0] & 0x80)
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        length = int.from_bytes(await reader.readexactly(2), "big")
    elif length == 127:
        length = int.from_bytes(await reader.readexactly(8), "big")
    mask = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if mask:
        payload = _apply_mask(payload, mask)
    return fin, opcode, masked, payload


class _Peer:
    """Server side of one accepted connection."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def send_text(self, text: str) -> None:
        self._writer.write(encode_frame(0x1, text.encode("utf-8")))
        await self._writer.drain()

    async def send_raw(self, opcode: int, payload: bytes, *, fin: bool = True) -> None:
        self._writer.write(encode_frame(opcode, payload, fin=fin))
        await self._writer.drain()

    async def read_frame(self) -> tuple[bool, int, bool, bytes]:
        return await _read_client_frame(self._reader)


OnText = Callable[[str, _Peer], Awaitable[object]]


class _Server:
    """A tiny WebSocket server whose handshake can be sabotaged per test."""

    def __init__(
        self,
        on_text: OnText | None = None,
        *,
        mode: str = "ok",
        coalesced: bytes = b"",
    ) -> None:
        self._on_text = on_text
        self._mode = mode
        self._coalesced = coalesced
        self.pongs: list[bytes] = []
        self._server: asyncio.AbstractServer | None = None
        self.url = ""

    async def __aenter__(self) -> _Server:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/devtools/browser/test"
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 1.0)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return
        key = ""
        for line in head.decode("latin-1").split("\r\n")[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "sec-websocket-key":
                key = value.strip()
        if self._mode == "bad-accept":
            response = (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Accept: bogus\r\n\r\n"
            )
        elif self._mode == "forbidden":
            response = "HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"
        elif self._mode == "extension":
            response = (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept_key(key)}\r\n"
                "Sec-WebSocket-Extensions: permessage-deflate\r\n\r\n"
            )
        elif self._mode == "garbage":
            response = "NOT-HTTP\r\n\r\n"
        elif self._mode == "bad-status":
            response = "HTTP/1.1 nope\r\n\r\n"
        else:
            response = (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept_key(key)}\r\n\r\n"
            )
        writer.write(response.encode("latin-1") + self._coalesced)
        await writer.drain()
        if self._mode != "ok":
            await asyncio.sleep(0.05)
            writer.close()
            return
        peer = _Peer(reader, writer)
        try:
            while True:
                _fin, opcode, masked, payload = await _read_client_frame(reader)
                if not masked:
                    raise AssertionError("client frames must be masked")
                if opcode == 0x8:
                    break
                if opcode == 0xA:
                    self.pongs.append(payload)
                    continue
                if opcode == 0x1 and self._on_text is not None:
                    control = await self._on_text(payload.decode("utf-8"), peer)
                    if control == "close":
                        break
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()


def _run(coro: Awaitable[object]) -> object:
    return asyncio.run(coro)


async def _connect(server: _Server, **kwargs: object) -> CDPConnection:
    return await CDPConnection.connect(server.url, **kwargs)


async def _wait_closed(conn: CDPConnection, delay: float = 0.05) -> None:
    await asyncio.sleep(delay)
    await conn.close()


# --- RFC 6455 framing --------------------------------------------------------


def test_accept_key_matches_the_rfc_example() -> None:
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_apply_mask_round_trips_and_handles_short_payloads() -> None:
    key = b"\x01\x02\x03\x04"
    assert _apply_mask(b"", key) == b""
    for payload in (b"a", b"ab", b"abcd", b"abcdefghij", bytes(range(256))):
        masked = _apply_mask(payload, key)
        assert _apply_mask(masked, key) == payload
    assert _apply_mask(b"a", key) == bytes([ord("a") ^ 1])


def test_encode_frame_uses_the_three_length_forms() -> None:
    short = encode_frame(0x1, b"hi")
    assert short == bytes([0x81, 0x02]) + b"hi"

    medium_payload = b"x" * 300
    medium = encode_frame(0x1, medium_payload)
    assert medium[0] == 0x81
    assert medium[1] == 126
    assert int.from_bytes(medium[2:4], "big") == 300
    assert medium[4:] == medium_payload

    large_payload = b"y" * 70000
    large = encode_frame(0x1, large_payload, fin=False)
    assert large[0] == 0x01
    assert large[1] == 127
    assert int.from_bytes(large[2:10], "big") == 70000
    assert large[10:] == large_payload


def test_encode_frame_masks_when_a_key_is_given() -> None:
    key = b"\x10\x20\x30\x40"
    frame = encode_frame(0x1, b"hello", mask_key=key)
    assert frame[0] == 0x81
    assert frame[1] == 0x80 | 5
    assert frame[2:6] == key
    assert _apply_mask(frame[6:], key) == b"hello"


def test_encode_frame_rejects_a_wrong_length_mask_key() -> None:
    with pytest.raises(ValueError):
        encode_frame(0x1, b"x", mask_key=b"abc")


def test_parse_http_head_handles_valid_and_malformed_responses() -> None:
    status, headers, remainder = _parse_http_head(
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: abc\r\n\r\nleftover"
    )
    assert status == 101
    assert headers["upgrade"] == "websocket"
    assert headers["sec-websocket-accept"] == "abc"
    assert remainder == b"leftover"

    with pytest.raises(CDPError, match="malformed WebSocket handshake response"):
        _parse_http_head(b"\r\n\r\n")
    with pytest.raises(CDPError, match="malformed WebSocket handshake response"):
        _parse_http_head(b"NOPE 101\r\n\r\n")
    with pytest.raises(CDPError, match="malformed WebSocket handshake status"):
        _parse_http_head(b"HTTP/1.1 nope\r\n\r\n")


# --- WebSocket client --------------------------------------------------------


def test_websocket_client_rejects_non_ws_schemes() -> None:
    with pytest.raises(CDPError, match="only loopback ws://"):
        _run(WebSocketClient.connect("http://127.0.0.1:9/devtools"))


def test_websocket_client_pings_pongs_and_closes() -> None:
    async def scenario() -> None:
        seen: list[tuple[str, bytes]] = []

        async def on_text(text: str, peer: _Peer) -> None:
            if text == "ping-me":
                await peer.send_raw(0x9, b"hb")
                _fin, opcode, _masked, payload = await peer.read_frame()
                seen.append(("pong", payload))
                assert opcode == 0xA
                await peer.send_text("after-pong")
            elif text == "bye":
                await peer.send_raw(0x8, (1000).to_bytes(2, "big"))
                return "close"
            return None

        async with _Server(on_text) as server:
            ws = await WebSocketClient.connect(server.url, timeout=2)
            await ws.send_text("ping-me")
            assert await ws.recv_text() == "after-pong"
            assert seen == [("pong", b"hb")]
            await ws.send_text("bye")
            with pytest.raises(CDPConnectionClosed):
                await ws.recv_text()
            await ws.close()
            await ws.close()  # idempotent

    _run(scenario())


def test_websocket_client_reassembles_fragmented_messages() -> None:
    async def scenario() -> None:
        async def on_text(text: str, peer: _Peer) -> None:
            body = json.dumps({"id": json.loads(text)["id"], "result": {"frag": True}}).encode()
            await peer.send_raw(0x1, body[:5], fin=False)
            await peer.send_raw(0x0, body[5:11], fin=False)
            await peer.send_raw(0x0, body[11:], fin=True)
            return None

        async with _Server(on_text) as server:
            conn = await _connect(server)
            result = await conn.send("Frag.go", timeout=2)
            assert result == {"frag": True}
            await _wait_closed(conn)

    _run(scenario())


def test_websocket_client_reads_a_frame_coalesced_with_the_handshake() -> None:
    async def scenario() -> None:
        first = encode_frame(0x1, b"immediate")
        async with _Server(mode="ok", coalesced=first) as server:
            ws = await WebSocketClient.connect(server.url, timeout=2)
            assert await ws.recv_text() == "immediate"
            await ws.close()

    _run(scenario())


def test_websocket_client_rejects_a_bad_accept_key_or_extension() -> None:
    async def scenario() -> None:
        async with _Server(mode="bad-accept") as server:
            with pytest.raises(CDPError, match="accept key"):
                await WebSocketClient.connect(server.url, timeout=2)
        async with _Server(mode="forbidden") as server:
            with pytest.raises(CDPError, match="HTTP 403"):
                await WebSocketClient.connect(server.url, timeout=2)
        async with _Server(mode="extension") as server:
            with pytest.raises(CDPError, match="extension"):
                await WebSocketClient.connect(server.url, timeout=2)
        async with _Server(mode="garbage") as server:
            with pytest.raises(CDPError, match="malformed"):
                await WebSocketClient.connect(server.url, timeout=2)
        async with _Server(mode="bad-status") as server:
            with pytest.raises(CDPError, match="malformed"):
                await WebSocketClient.connect(server.url, timeout=2)

    _run(scenario())


def test_websocket_client_refuses_unknown_opcodes_orphan_continuations_and_big_frames() -> None:
    async def scenario() -> None:
        async def weird(text: str, peer: _Peer) -> None:
            if text == "opcode":
                await peer.send_raw(0x3, b"???")
            elif text == "orphan":
                await peer.send_raw(0x0, b"orphan", fin=True)
            elif text == "big":
                await peer.send_raw(0x1, b"z" * 64)
            return None

        async with _Server(weird) as server:
            ws = await WebSocketClient.connect(server.url, timeout=2)
            await ws.send_text("opcode")
            with pytest.raises(CDPError, match="unsupported websocket opcode"):
                await ws.recv_text()
            await ws.close()

        async with _Server(weird) as server:
            ws = await WebSocketClient.connect(server.url, timeout=2)
            await ws.send_text("orphan")
            with pytest.raises(CDPError, match="unexpected websocket continuation"):
                await ws.recv_text()
            await ws.close()

        async with _Server(weird) as server:
            ws = await WebSocketClient.connect(server.url, timeout=2)
            ws._max_message_bytes = 16  # exercise the bound without a 64 MB payload
            await ws.send_text("big")
            with pytest.raises(CDPError, match="exceeds the message size limit"):
                await ws.recv_text()
            await ws.close()

    _run(scenario())


# --- CDP connection ----------------------------------------------------------


def _rpc(text: str, peer: _Peer) -> Awaitable[None]:
    async def handle() -> None:
        message = json.loads(text)
        method = message.get("method")
        message_id = message.get("id")
        if method == "Echo.echo":
            result = {
                "params": message.get("params", {}),
                "sessionId": message.get("sessionId", ""),
            }
            await peer.send_text(json.dumps({"id": message_id, "result": result}))
        elif method == "Echo.fail":
            await peer.send_text(
                json.dumps({"id": message_id, "error": {"code": -32000, "message": "boom", "data": "extra"}})
            )
        elif method == "Echo.silent":
            return
        elif method == "Echo.noise":
            await peer.send_text("not json")
            await peer.send_text("[1, 2, 3]")
            await peer.send_text(json.dumps({"method": "Unheard.event", "params": {}}))
            await peer.send_text(json.dumps({"id": message_id, "result": {"clean": True}}))
        elif method == "Echo.event":
            await peer.send_text(json.dumps({"method": "Test.event", "params": {"n": 1}, "sessionId": "s1"}))
            await peer.send_text(json.dumps({"method": "Test.event", "params": {"n": 2}, "sessionId": "s2"}))
            await peer.send_text(json.dumps({"id": message_id, "result": {}}))
        elif method == "Echo.ping":
            await peer.send_raw(0x9, b"cdp")
            _fin, opcode, _masked, payload = await peer.read_frame()
            assert opcode == 0xA
            await peer.send_text(json.dumps({"id": message_id, "result": {"pong": payload.decode()}}))
        elif method == "Echo.close":
            await peer.send_raw(0x8, (1000).to_bytes(2, "big"))
            return
        await asyncio.sleep(0)

    return handle()


def test_cdp_connection_round_trips_commands_sessions_and_errors() -> None:
    async def scenario() -> None:
        async with _Server(_rpc) as server:
            conn = await _connect(server, timeout=2, command_timeout=2)
            result = await conn.send("Echo.echo", {"a": 1}, session_id="sess-1")
            assert result == {"params": {"a": 1}, "sessionId": "sess-1"}
            assert await conn.send("Echo.noise", timeout=2) == {"clean": True}
            with pytest.raises(CDPError) as caught:
                await conn.send("Echo.fail")
            assert caught.value.code == -32000
            assert str(caught.value) == "boom"
            assert caught.value.data == "extra"
            with pytest.raises(CDPTimeoutError, match="Echo.silent"):
                await conn.send("Echo.silent", timeout=0.15)
            assert await conn.send("Echo.ping", timeout=2) == {"pong": "cdp"}
            await _wait_closed(conn)
            assert conn.closed
            with pytest.raises(CDPConnectionClosed):
                await conn.send("Echo.echo")

    _run(scenario())


def test_cdp_connection_dispatches_events_to_sync_and_async_handlers() -> None:
    async def scenario() -> None:
        async with _Server(_rpc) as server:
            conn = await _connect(server, timeout=2, command_timeout=2)
            seen: list[tuple[int, str]] = []
            async_seen: list[int] = []

            def sync_handler(params: dict[str, object], session: str) -> None:
                seen.append((int(params.get("n", 0)), session))

            async def async_handler(params: dict[str, object], _session: str) -> None:
                await asyncio.sleep(0)
                async_seen.append(int(params.get("n", 0)))

            def exploding(_params: dict[str, object], _session: str) -> None:
                raise RuntimeError("handler bug")

            remove_sync = conn.add_handler("Test.event", sync_handler)
            conn.add_handler("Test.event", exploding)
            conn.add_handler("Test.event", async_handler)

            waiter = asyncio.create_task(
                conn.wait_for("Test.event", predicate=lambda p: p.get("n") == 2, session_id="s2", timeout=2)
            )
            await asyncio.sleep(0)
            await conn.send("Echo.event", timeout=2)
            assert await waiter == {"n": 2}
            await asyncio.sleep(0.05)
            assert seen == [(1, "s1"), (2, "s2")]
            assert async_seen == [1, 2]
            # Removing the handler stops delivery, and the reader survives the
            # exploding handler registered in between.
            remove_sync()
            seen.clear()
            await conn.send("Echo.event", timeout=2)
            await asyncio.sleep(0.05)
            assert seen == []

            with pytest.raises(CDPTimeoutError, match="Test.event"):
                await conn.wait_for("Test.event", predicate=lambda _p: False, timeout=0.1)

            await _wait_closed(conn)

    _run(scenario())


def test_cdp_connection_fails_pending_commands_when_the_peer_closes() -> None:
    async def scenario() -> None:
        async with _Server(_rpc) as server:
            conn = await _connect(server, timeout=2, command_timeout=5)
            with pytest.raises(CDPConnectionClosed):
                await conn.send("Echo.close", timeout=3)
            await asyncio.sleep(0.05)
            assert conn.closed
            with pytest.raises(CDPConnectionClosed):
                await conn.send("Echo.echo", timeout=1)
            await conn.close()

    _run(scenario())


# --- process launch and discovery -------------------------------------------


def test_chromium_args_mirror_the_governed_launch_boundaries() -> None:
    args = chromium_args(user_data_dir="/tmp/profile", headless=True, proxy="http://127.0.0.1:7777")
    assert "--remote-debugging-port=0" in args
    assert "--user-data-dir=/tmp/profile" in args
    assert "--headless=new" in args
    assert "--no-sandbox" in args
    assert "--proxy-server=http://127.0.0.1:7777" in args
    assert "--proxy-bypass-list=<-loopback>" in args
    assert args[-1] == "about:blank"

    headed = chromium_args(user_data_dir="/tmp/profile", headless=False, sandbox=True, extra_args=["--no-sandbox"])
    assert "--new-window" in headed
    assert "--headless=new" not in headed
    # sandbox=True keeps the OS sandbox, and an identical extra flag is not duplicated.
    assert headed.count("--no-sandbox") == 1
    no_proxy = chromium_args(user_data_dir="/tmp/profile")
    assert not any(item.startswith("--proxy-server") for item in no_proxy)


def test_launch_chromium_reports_a_missing_executable() -> None:
    with pytest.raises(CDPError, match="browser executable not found"):
        _run(launch_chromium("/definitely/not/a/browser", startup_timeout=1))


def test_browser_candidates_prefers_explicit_env_and_playwright_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit-chrome"
    explicit.write_bytes(b"")
    env_exe = tmp_path / "env-chrome"
    env_exe.write_bytes(b"")

    root = tmp_path / "pw"
    build = root / "chromium-9999" / "chrome-win64"
    build.mkdir(parents=True)
    pw_exe = build / "chrome.exe"
    pw_exe.write_bytes(b"")
    shell = root / "chromium_headless_shell-9999" / "chrome-win"
    shell.mkdir(parents=True)
    (shell / "headless_shell.exe").write_bytes(b"")

    monkeypatch.setattr(readiness, "playwright_browser_roots", lambda: [root])
    monkeypatch.setattr(devtools, "playwright_browser_roots", lambda: [root])
    monkeypatch.setenv("WEBLENS_BROWSER_EXECUTABLE", str(env_exe))

    candidates = browser_candidates(str(explicit))
    assert candidates[0] == explicit
    assert candidates[1] == env_exe
    assert pw_exe in candidates
    assert candidates.index(pw_exe) < len(candidates)
    assert find_browser(str(explicit)) == explicit

    monkeypatch.delenv("WEBLENS_BROWSER_EXECUTABLE", raising=False)
    assert find_browser("") == pw_exe

    monkeypatch.setattr(devtools, "playwright_browser_roots", lambda: [tmp_path / "missing-root"])
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(devtools.shutil, "which", lambda _name: None)
    assert find_browser("") is None
    with pytest.raises(CDPError, match="browser executable not found"):
        _run(launch_chromium(str(tmp_path / "nope"), startup_timeout=1))


def test_chromium_process_stop_removes_its_profile(tmp_path: Path) -> None:
    class _FakeProcess:
        pid = 4242
        returncode = None

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            if self.returncode is None:
                self.returncode = 0
            return int(self.returncode)

    profile = tmp_path / "weblens-cdp-x"
    profile.mkdir()
    (profile / "marker").write_text("x", encoding="utf-8")
    fake = _FakeProcess()
    proc = devtools.ChromiumProcess(
        process=fake,  # type: ignore[arg-type]
        ws_url="ws://127.0.0.1:1/devtools/browser/x",
        executable=Path("/bin/true"),
        user_data_dir=profile,
    )
    assert proc.running
    assert proc.pid == 4242
    _run(proc.stop())
    assert fake.terminated
    assert not profile.exists()

    # A second stop on an already-exited process is a no-op.
    fake.returncode = 0
    _run(proc.stop(remove_profile=False))


def test_module_exports_the_documented_surface() -> None:
    for name in devtools.__all__:
        assert hasattr(devtools, name)


# --- edge paths --------------------------------------------------------------


def test_read_http_head_rejects_closed_and_oversized_responses() -> None:
    class _Reader:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def read(self, _size: int) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    async def scenario() -> None:
        with pytest.raises(CDPError, match="connection closed during the WebSocket handshake"):
            await devtools._read_http_head(_Reader([]))  # type: ignore[arg-type]
        with pytest.raises(CDPError, match="handshake response head is too large"):
            await devtools._read_http_head(_Reader([b"x" * 70000]))  # type: ignore[arg-type]
        assert await devtools._read_http_head(_Reader([b"HTTP/1.1 101 OK\r\n\r\nrest"]))  # type: ignore[arg-type]

    _run(scenario())


def test_websocket_client_keeps_the_query_string_and_accepts_masked_and_long_frames() -> None:
    async def scenario() -> None:
        async def on_text(text: str, peer: _Peer) -> None:
            if text == "long":
                # A 127-form length header, plus a masked server frame and an
                # unsolicited pong before the reply.
                await peer.send_raw(0xA, b"late-pong")
                await peer._writer.drain()
                body = json.dumps({"id": 9001, "result": {"ok": True}}).encode()
                peer._writer.write(encode_frame(0x1, body, mask_key=b"\x01\x02\x03\x04"))
                await peer.send_raw(0x1, b"")
                await peer._writer.drain()
                peer._writer.write(encode_frame(0x1, b"q" * 70000))
                await peer._writer.drain()
                return None
            return None

        async with _Server(on_text) as server:
            ws = await WebSocketClient.connect(server.url + "?token=abc", timeout=2)
            await ws.send_text("long")
            # The unsolicited pong is skipped, then the masked reply, the empty
            # frame and the 70000-byte frame all decode in order.
            first = await ws.recv_text()
            assert json.loads(first)["id"] == 9001
            second = await ws.recv_text()
            assert second == ""
            third = await ws.recv_text()
            assert len(third) == 70000
            await ws.close()

    _run(scenario())


def test_websocket_client_bounds_reassembled_messages() -> None:
    async def scenario() -> None:
        async def on_text(text: str, peer: _Peer) -> None:
            if text == "split":
                await peer.send_raw(0x1, b"a" * 10, fin=False)
                await peer.send_raw(0x0, b"b" * 10, fin=True)
            return None

        async with _Server(on_text) as server:
            ws = await WebSocketClient.connect(server.url, timeout=2)
            ws._max_message_bytes = 16
            await ws.send_text("split")
            with pytest.raises(CDPError, match="message exceeds the message size limit"):
                await ws.recv_text()
            await ws.close()

    _run(scenario())


def test_cdp_connection_ignores_unknown_replies_and_malformed_events() -> None:
    async def scenario() -> None:
        async def rpc(text: str, peer: _Peer) -> None:
            message = json.loads(text)
            if message.get("method") == "Noise.round":
                await peer.send_text(json.dumps({"id": 987654, "result": {"stale": True}}))
                await peer.send_text(json.dumps({"params": {}}))
                await peer.send_text(json.dumps({"id": message["id"], "result": {"fresh": True}}))
            elif message.get("method") == "Events.fire":
                await peer.send_text(json.dumps({"method": "Test.event", "params": {"n": 1}}))
                await peer.send_text(json.dumps({"id": message["id"], "result": {}}))

        async with _Server(rpc) as server:
            conn = await _connect(server, timeout=2, command_timeout=2)
            assert await conn.send("Noise.round", timeout=2) == {"fresh": True}

            async def slow(_params: dict[str, object], _session: str) -> None:
                await asyncio.sleep(30)

            conn.add_handler("Test.event", slow)
            # A handler whose predicate rejects the event leaves wait_for pending.
            waiter = asyncio.create_task(conn.wait_for("Test.event", predicate=lambda p: p.get("n") == 99, timeout=0.2))
            assert await conn.send("Events.fire", timeout=2) == {}
            with pytest.raises(CDPTimeoutError, match="Test.event"):
                await waiter

            # Closing cancels handler tasks that were queued; a second close is a no-op.
            await conn.close()
            await conn.close()
            assert conn.closed

    _run(scenario())


def test_finish_stderr_handles_slow_and_cancelled_helpers() -> None:
    async def scenario() -> None:
        async def never() -> None:
            await asyncio.sleep(30)

        slow = asyncio.create_task(never())
        await devtools._finish_stderr(slow)
        assert slow.cancelled()

        cancelled = asyncio.create_task(never())
        cancelled.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancelled
        await devtools._finish_stderr(cancelled)

        done = asyncio.create_task(asyncio.sleep(0))
        await devtools._finish_stderr(done)
        await devtools._finish_stderr(None)

    _run(scenario())


def test_launch_chromium_reports_spawn_errors_and_missing_devtools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "fake-chrome.exe"
    exe.write_bytes(b"not a browser")

    async def refusing_exec(*_args: object, **_kwargs: object) -> object:
        raise OSError("privilege denied")

    monkeypatch.setattr(devtools.asyncio, "create_subprocess_exec", refusing_exec)
    with pytest.raises(CDPError, match="could not start browser"):
        _run(launch_chromium(exe, temp_root=tmp_path / "t1", startup_timeout=1))
    leftovers = list((tmp_path / "t1").glob("weblens-cdp-*"))
    assert leftovers == []

    class _Stderr:
        async def readline(self) -> bytes:
            await asyncio.sleep(0.01)
            return b""

    class _DeadProcess:
        pid = 1234
        returncode: int | None = None

        def __init__(self) -> None:
            self.stderr = _Stderr()

        async def wait(self) -> int:
            await asyncio.sleep(0.02)
            self.returncode = 0x80000003
            return self.returncode

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

    dead = _DeadProcess()

    async def exiting_exec(*_args: object, **_kwargs: object) -> object:
        return dead

    monkeypatch.setattr(devtools.asyncio, "create_subprocess_exec", exiting_exec)
    with pytest.raises(CDPError, match=r"browser did not expose DevTools.*sandbox"):
        _run(launch_chromium(exe, temp_root=tmp_path / "t2", startup_timeout=0.3))
    assert list((tmp_path / "t2").glob("weblens-cdp-*")) == []


def test_short_scratch_base_keeps_tmpdir_within_the_unix_socket_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows has no UNIX sockets, and a short profile path fits on POSIX.
    assert devtools._short_scratch_base(Path("/tmp/profile"), posix=False) is None
    assert devtools._short_scratch_base(Path("/tmp/profile"), posix=True) is None

    # ``<profile>/scratch`` plus Chromium's singleton suffix just under the limit
    # stays in the profile; one byte more must move TMPDIR to a short base.
    fits_len = devtools._SOCKET_PATH_LIMIT - devtools._SINGLETON_SOCKET_SUFFIX - len("/scratch") - 1
    fits = Path("/" + "x" * (fits_len - 1))
    assert len(str(fits / "scratch")) + devtools._SINGLETON_SOCKET_SUFFIX == devtools._SOCKET_PATH_LIMIT - 1
    assert devtools._short_scratch_base(fits, posix=True) is None
    too_long = Path("/" + "x" * fits_len)

    short = tmp_path / "short"
    short.mkdir()
    monkeypatch.setattr(devtools, "_POSIX_SHORT_TMP_BASES", (str(short),))
    assert devtools._short_scratch_base(too_long, posix=True) == short

    # No usable short base: keep the profile-local scratch directory.
    monkeypatch.setattr(devtools, "_POSIX_SHORT_TMP_BASES", (str(tmp_path / "missing"),))
    assert devtools._short_scratch_base(too_long, posix=True) is None


def test_launch_chromium_uses_a_short_scratch_dir_when_the_profile_path_is_deep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "fake-chrome.exe"
    exe.write_bytes(b"not a browser")
    short = tmp_path / "short"
    short.mkdir()
    monkeypatch.setattr(devtools, "_short_scratch_base", lambda _profile: short)

    class _Stderr:
        def __init__(self) -> None:
            self.lines = [b"DevTools listening on ws://127.0.0.1:9222/devtools/browser/x\n"]

        async def readline(self) -> bytes:
            return self.lines.pop(0) if self.lines else b""

    class _LiveProcess:
        pid = 4321

        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stderr = _Stderr()
            self.terminated = False

        async def wait(self) -> int:
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

    proc = _LiveProcess()
    seen: dict[str, object] = {}

    async def spawning_exec(*args: object, **kwargs: object) -> object:
        seen["args"] = args
        seen["env"] = kwargs.get("env")
        return proc

    monkeypatch.setattr(devtools.asyncio, "create_subprocess_exec", spawning_exec)

    async def scenario() -> tuple[Path, Path]:
        launched = await launch_chromium(exe, temp_root=tmp_path / "t1", startup_timeout=2)
        env = seen["env"]
        assert isinstance(env, dict)
        tmpdir = Path(str(env["TMPDIR"]))
        scratch = launched.scratch_dir
        assert scratch is not None
        assert tmpdir == scratch
        assert scratch.name.startswith("wlcdp-")
        assert scratch.parent == short
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == str(scratch)
        assert launched.user_data_dir.parent == tmp_path / "t1"
        argv = [str(item) for item in seen["args"]]  # type: ignore[union-attr]
        assert f"--user-data-dir={launched.user_data_dir}" in argv
        assert launched.ws_url == "ws://127.0.0.1:9222/devtools/browser/x"
        await launched.stop()
        return launched.user_data_dir, scratch

    profile, scratch = _run(scenario())
    assert proc.terminated
    assert not profile.exists()
    assert not scratch.exists()


def test_launch_chromium_cleans_an_external_scratch_dir_on_every_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "fake-chrome.exe"
    exe.write_bytes(b"not a browser")
    short = tmp_path / "short"
    short.mkdir()
    monkeypatch.setattr(devtools, "_short_scratch_base", lambda _profile: short)

    async def refusing_exec(*_args: object, **_kwargs: object) -> object:
        raise OSError("privilege denied")

    monkeypatch.setattr(devtools.asyncio, "create_subprocess_exec", refusing_exec)
    with pytest.raises(CDPError, match="could not start browser"):
        _run(launch_chromium(exe, temp_root=tmp_path / "t1", startup_timeout=1))
    assert list(short.glob("wlcdp-*")) == []
    assert list((tmp_path / "t1").glob("weblens-cdp-*")) == []

    class _Stderr:
        async def readline(self) -> bytes:
            await asyncio.sleep(0.01)
            return b""

    class _DeadProcess:
        pid = 1234
        returncode: int | None = None

        def __init__(self) -> None:
            self.stderr = _Stderr()

        async def wait(self) -> int:
            await asyncio.sleep(0.02)
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

    dead = _DeadProcess()

    async def exiting_exec(*_args: object, **_kwargs: object) -> object:
        return dead

    monkeypatch.setattr(devtools.asyncio, "create_subprocess_exec", exiting_exec)
    with pytest.raises(CDPError, match="browser did not expose DevTools"):
        _run(launch_chromium(exe, temp_root=tmp_path / "t2", startup_timeout=0.3))
    assert list(short.glob("wlcdp-*")) == []
    assert list((tmp_path / "t2").glob("weblens-cdp-*")) == []


def test_launch_chromium_keeps_the_profile_scratch_when_the_short_base_is_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "fake-chrome.exe"
    exe.write_bytes(b"not a browser")
    short = tmp_path / "short"
    short.mkdir()
    monkeypatch.setattr(devtools, "_short_scratch_base", lambda _profile: short)
    real_mkdtemp = devtools.tempfile.mkdtemp
    calls = {"n": 0}

    def flaky_mkdtemp(*args: object, **kwargs: object) -> str:
        calls["n"] += 1
        if calls["n"] == 2:  # the profile succeeds; the short scratch dir does not
            raise OSError("disk full")
        return real_mkdtemp(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(devtools.tempfile, "mkdtemp", flaky_mkdtemp)
    seen: dict[str, object] = {}

    async def refusing_exec(*_args: object, **kwargs: object) -> object:
        seen["env"] = kwargs.get("env")
        raise OSError("privilege denied")

    monkeypatch.setattr(devtools.asyncio, "create_subprocess_exec", refusing_exec)
    with pytest.raises(CDPError, match="could not start browser"):
        _run(launch_chromium(exe, temp_root=tmp_path / "t1", startup_timeout=1))
    env = seen["env"]
    assert isinstance(env, dict)
    tmpdir = Path(str(env["TMPDIR"]))
    assert tmpdir.name == "scratch"
    assert tmpdir.parent.parent == tmp_path / "t1"
    assert list(short.glob("wlcdp-*")) == []


def test_browser_candidates_covers_macos_linux_and_unreadable_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = tmp_path / "chrome"
    exe.write_bytes(b"")

    class _Unreadable:
        def is_dir(self) -> bool:
            return True

        def iterdir(self) -> object:
            raise PermissionError("denied")

    monkeypatch.setattr(devtools, "playwright_browser_roots", lambda: [_Unreadable()])
    monkeypatch.delenv("WEBLENS_BROWSER_EXECUTABLE", raising=False)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(devtools, "_MACOS_BROWSER_PATHS", (str(exe),))
    assert browser_candidates("") == [exe]

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(devtools.shutil, "which", lambda name: str(exe) if name == "chromium" else None)
    assert browser_candidates("") == [exe]
