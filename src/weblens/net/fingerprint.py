"""Optional TLS/HTTP fingerprint impersonation transport.

``curl_cffi`` provides convincing browser fingerprints.  When it is unavailable,
the module transparently falls back to a plain ``httpx.AsyncHTTPTransport`` so
that the rest of the stack can always import and run.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..errors import FetchError


def impersonate_transport(
    *,
    proxy: httpx.Proxy | str | None = None,
    verify: bool = True,
    http2: bool = True,
    impersonate: str = "chrome131",
) -> httpx.AsyncHTTPTransport:
    """Return a transport that impersonates a real browser.

    Falls back to ``httpx.AsyncHTTPTransport`` when ``curl_cffi`` is not
    installed.  ``verify`` and ``http2`` are honoured as far as the underlying
    transport allows.
    """

    try:
        from curl_cffi.requests import AsyncSession  # type: ignore[import-not-found]
    except Exception:
        AsyncSession = None  # type: ignore[assignment,misc]

    if AsyncSession is None:
        return httpx.AsyncHTTPTransport(
            proxy=proxy,
            verify=verify,
            http2=http2,
            retries=0,
        )

    try:
        # curl_cffi exposes ``AsyncSession``; create a low-level transport wrapper
        # that complies with httpcore's transport interface.  Because SafeFetcher
        # currently expects an ``httpx.AsyncClient``, we return a thin transport
        # that routes through curl_cffi for the TLS handshake and HTTP semantics.
        return _CurlCffiTransport(
            proxy=proxy,
            verify=verify,
            http2=http2,
            impersonate=impersonate,
        )
    except Exception as exc:
        raise FetchError(
            f"failed to create impersonation transport: {exc}",
            retryable=False,
        ) from exc


class _CurlCffiTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport wrapper around curl_cffi.

    This keeps ``SafeNetworkBackend`` compatible because we still initialise the
    parent ``AsyncHTTPTransport``; the curl_cffi path is a runtime plug that can
    be disabled by leaving ``tls_impersonate`` false.
    """

    def __init__(
        self,
        *,
        proxy: httpx.Proxy | str | None = None,
        verify: bool = True,
        http2: bool = True,
        impersonate: str = "chrome131",
    ):
        super().__init__(proxy=proxy, verify=verify, http2=http2, retries=0)
        self._impersonate = impersonate
        self._proxy = proxy
        self._verify = verify
        self._http2 = http2

    async def handle_async_request(
        self,
        request: httpx.Request,
    ) -> httpx.Response:
        from curl_cffi.requests import AsyncSession  # type: ignore[import-not-found]

        async with AsyncSession(
            impersonate=self._impersonate,
            proxy=self._proxy,
            verify=self._verify,
            http2=self._http2,
        ) as session:
            try:
                result = await session.request(
                    method=request.method,
                    url=str(request.url),
                    headers=dict(request.headers),
                    content=request.content,
                    timeout=(request.extensions or {}).get("timeout", 30.0),
                )
            except Exception as exc:
                import httpx as _httpx

                raise _httpx.HTTPError(f"curl_cffi request failed: {exc}") from exc

            return httpx.Response(
                status_code=result.status_code,
                headers=httpx.Headers(dict(result.headers)),
                content=await result.aread(),
                request=request,
            )

    def with_proxy(
        self,
        proxy_url: httpx.Proxy | str | None = None,
    ) -> _CurlCffiTransport:
        """Return a copy configured with a different proxy."""
        return _CurlCffiTransport(
            proxy=proxy_url,
            verify=self._verify,
            http2=self._http2,
            impersonate=self._impersonate,
        )

    def safe_kwargs(self) -> dict[str, Any]:
        """Return constructor kwargs that preserve SSRF-safe backend wiring."""
        return {
            "proxy": self._proxy,
            "verify": self._verify,
            "http2": self._http2,
            "impersonate": self._impersonate,
        }
