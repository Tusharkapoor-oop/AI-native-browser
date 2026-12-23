"""Content-encoding negotiation regressions.

The keyless-provider regression had one root cause: ``HeaderRotator`` always
advertised ``Accept-Encoding: gzip, deflate, br``. When the optional Brotli
decoder is not installed, httpx yields the raw Brotli bytes instead of raising,
so the Bing, Yahoo and DuckDuckGo parsers received binary garbage and silently
returned zero hits. The client must advertise only encodings it can decode and
must refuse to hand an undecodable body to a parser.
"""

from __future__ import annotations

import gzip

import httpx
import pytest

from weblens.cache import Cache
from weblens.config import Settings
from weblens.errors import FetchError
from weblens.net import headers as headers_mod
from weblens.net.client import SafeFetcher, _content_decodable
from weblens.net.headers import HeaderRotator


def _settings(tmp_path) -> Settings:
    return Settings(
        cache_dir=tmp_path,
        cache_enabled=False,
        max_redirects=2,
        total_timeout_s=5.0,
        connect_timeout_s=1.0,
        read_timeout_s=1.0,
        request_max_attempts=1,
    )


def test_header_rotator_does_not_advertise_brotli_without_a_decoder(monkeypatch):
    monkeypatch.setattr(headers_mod, "_brotli_available", lambda: False)
    encoding = HeaderRotator().fetch_headers("bing.com")["Accept-Encoding"]
    assert encoding == "gzip, deflate"
    assert "br" not in [part.strip() for part in encoding.split(",")]


def test_header_rotator_advertises_brotli_when_a_decoder_is_installed(monkeypatch):
    monkeypatch.setattr(headers_mod, "_brotli_available", lambda: True)
    encoding = HeaderRotator().fetch_headers("bing.com")["Accept-Encoding"]
    assert "br" in [part.strip() for part in encoding.split(",")]


def test_content_decodable_matches_the_installed_decoders(monkeypatch):
    monkeypatch.setattr(headers_mod, "_brotli_available", lambda: False)
    assert _content_decodable("")
    assert _content_decodable("identity")
    assert _content_decodable("gzip")
    assert _content_decodable("gzip, deflate")
    assert not _content_decodable("br")
    assert not _content_decodable("gzip, br")
    assert not _content_decodable("zstd")
    monkeypatch.setattr(headers_mod, "_brotli_available", lambda: True)
    assert _content_decodable("br")
    assert _content_decodable("gzip, br")


@pytest.mark.asyncio
async def test_gzip_bodies_are_still_decoded_transparently(tmp_path, respx_mock):
    fetcher = SafeFetcher(_settings(tmp_path), Cache(_settings(tmp_path)))
    url = "https://example.com/gzip"
    body = gzip.compress(b"<html>compressed ok</html>")
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/html", "content-encoding": "gzip"},
            content=body,
        )
    )
    try:
        resp = await fetcher.fetch(url, use_cache=False)
        assert resp.text == "<html>compressed ok</html>"
        assert resp.headers.get("content-encoding") == "gzip"
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_undecodable_body_is_retried_with_identity_headers(tmp_path, respx_mock, monkeypatch):
    monkeypatch.setattr(headers_mod, "_brotli_available", lambda: False)
    s = _settings(tmp_path)
    fetcher = SafeFetcher(s, Cache(s))
    url = "https://example.com/brotli"
    route = respx_mock.get(url).mock(
        side_effect=[
            httpx.Response(
                200,
                headers={"content-type": "text/html", "content-encoding": "br"},
                content=b"\x0b\x00not-really-brotli",
            ),
            httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>ok</html>"),
        ]
    )
    try:
        resp = await fetcher.fetch(url, use_cache=False)
        assert resp.text == "<html>ok</html>"
        assert len(route.calls) == 2
        first = route.calls[0].request.headers.get("accept-encoding", "")
        second = route.calls[1].request.headers.get("accept-encoding", "")
        assert "br" not in [part.strip() for part in first.split(",")]
        assert second == "identity"
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_undecodable_body_raises_instead_of_returning_garbage(tmp_path, respx_mock, monkeypatch):
    monkeypatch.setattr(headers_mod, "_brotli_available", lambda: False)
    s = _settings(tmp_path)
    fetcher = SafeFetcher(s, Cache(s))
    url = "https://example.com/always-brotli"
    respx_mock.get(url).mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/html", "content-encoding": "br"},
            content=b"\x0b\x00not-really-brotli",
        )
    )
    try:
        with pytest.raises(FetchError) as exc:
            await fetcher.fetch(url, use_cache=False)
        assert "unsupported content-encoding" in exc.value.message
        assert "br" in exc.value.message
    finally:
        await fetcher.close()
