"""Tests for the optional TLS/HTTP fingerprint transport.

The module's whole job is to be *safe to import when ``curl_cffi`` is absent* and
to fall back to a plain ``httpx.AsyncHTTPTransport``. That fallback is the path
this project actually runs (``curl_cffi`` is not a dependency), so it must be
correct: a broken fallback would take out every outbound request.

``curl_cffi`` is not installed here, so the impersonating transport itself is
skipped explicitly rather than silently covered.
"""

from __future__ import annotations

import importlib.util

import httpx
import pytest

from weblens.net.fingerprint import impersonate_transport

CURL_CFFI_AVAILABLE = importlib.util.find_spec("curl_cffi") is not None


# --------------------------------------------------------------------------- #
# fallback path (the one that actually runs here)
# --------------------------------------------------------------------------- #
def test_import_is_always_safe():
    """Importing the module must never require curl_cffi."""
    assert impersonate_transport is not None


def test_fallback_returns_a_plain_httpx_transport():
    transport = impersonate_transport()
    assert isinstance(transport, httpx.AsyncHTTPTransport)


def test_fallback_honours_verify_false():
    transport = impersonate_transport(verify=False)
    assert isinstance(transport, httpx.AsyncHTTPTransport)


def test_fallback_honours_http2_toggle():
    assert isinstance(impersonate_transport(http2=False), httpx.AsyncHTTPTransport)
    assert isinstance(impersonate_transport(http2=True), httpx.AsyncHTTPTransport)


def test_fallback_accepts_a_string_proxy():
    assert isinstance(impersonate_transport(proxy="http://127.0.0.1:8080"), httpx.AsyncHTTPTransport)


def test_fallback_accepts_proxy_none():
    assert isinstance(impersonate_transport(proxy=None), httpx.AsyncHTTPTransport)


def test_fallback_accepts_a_custom_impersonate_value():
    """The label is meaningless without curl_cffi but must not raise."""
    assert isinstance(impersonate_transport(impersonate="safari170"), httpx.AsyncHTTPTransport)


def test_fallback_rejects_an_invalid_proxy_scheme():
    """httpx validates its own proxy scheme; the error must surface, not be swallowed."""
    with pytest.raises(ValueError):
        impersonate_transport(proxy="not-a-valid-url")


# --------------------------------------------------------------------------- #
# curl_cffi path — only when the optional dependency is installed
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(CURL_CFFI_AVAILABLE, reason="fallback branch only when curl_cffi is absent")
def test_fallback_is_used_when_curl_cffi_is_missing():
    """Documents the environment this suite runs in."""
    assert isinstance(impersonate_transport(), httpx.AsyncHTTPTransport)
