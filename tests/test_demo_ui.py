from __future__ import annotations

from starlette.requests import Request
from starlette.responses import HTMLResponse

from weblens import __version__
from weblens.cli import _ApiKeyAuth, _RateLimit
from weblens.demo import handle_demo_request
from weblens.errors import ErrCode, WebLensError
from weblens.tenancy import ApiKeyRegistry


class DummyService:
    async def search(self, query: str, max_results: int = 5):
        return {
            "status": "ok",
            "q": query,
            "n": 1,
            "res": [
                {
                    "t": f"Result for {query}",
                    "u": "https://example.org/test",
                    "s": "Test snippet content",
                    "p": "mock",
                }
            ],
            "tok": 42,
        }

    async def extract(self, url: str):
        return {
            "status": "ok",
            "u": url,
            "t": "Extracted Page",
            "ps": [
                {
                    "u": url,
                    "at": "2026-01-01T00:00:00Z",
                    "x": "# Heading\n\nContent paragraph.",
                    "s": [0, 29],
                    "h": "Heading",
                }
            ],
            "tok": 42,
        }

    async def deep_research(self, query: str, max_tokens: int = 1000):
        return {
            "status": "ok",
            "q": query,
            "n": 1,
            "f": [
                {
                    "c": f"Synthesized research for {query}",
                    "u": "https://example.org/source1",
                    "t": "Source One",
                    "at": "2026-01-01T00:00:00Z",
                    "s": [0, 12],
                }
            ],
            "gaps": ["no_source_for:missing"],
            "searched": 1,
            "tok": 42,
        }


def _make_request(
    path: str = "/", query_string: bytes = b"", headers: list[tuple[bytes, bytes]] | None = None
) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query_string,
        "headers": headers or [(b"accept", b"text/html"), (b"host", b"localhost:7860")],
    }
    return Request(scope)


async def test_demo_home_render():
    service = DummyService()
    req = _make_request()
    resp = await handle_demo_request(req, service)
    assert isinstance(resp, HTMLResponse)
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "WebLens" in body
    assert "Server Online" in body
    assert "/mcp" in body
    assert f"v{__version__}" in body
    assert "unkown0022" not in body


async def test_demo_search_action():
    service = DummyService()
    req = _make_request(query_string=b"action=search&q=python")
    resp = await handle_demo_request(req, service)
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "Result for python" in body
    assert "https://example.org/test" in body
    assert "Test snippet content" in body
    assert "Search Results (1)" in body


async def test_demo_extract_action():
    service = DummyService()
    req = _make_request(query_string=b"action=extract&url=https://example.org/doc")
    resp = await handle_demo_request(req, service)
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "Extracted Page" in body
    assert "Content paragraph" in body


async def test_demo_research_action():
    service = DummyService()
    req = _make_request(query_string=b"action=research&q=quantum")
    resp = await handle_demo_request(req, service)
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "Synthesized research for quantum" in body
    assert "https://example.org/source1" in body
    assert "no_source_for:missing" in body


async def test_demo_error_resilience():
    class FailingService:
        async def search(self, q: str, max_results: int = 5):
            raise RuntimeError("upstream timeout with https://internal.example/?token=secret")

    req = _make_request(query_string=b"action=search&q=fail")
    resp = await handle_demo_request(req, FailingService())
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "Search failed: internal error (RuntimeError)" in body
    assert "upstream timeout" not in body
    assert "token=secret" not in body


async def test_demo_surfaces_caller_safe_weblens_error():
    class BadInputService:
        async def extract(self, url: str):
            raise WebLensError("url must use http or https", code=ErrCode.BAD_INPUT)

    req = _make_request(query_string=b"action=extract&url=https://example.org/doc")
    resp = await handle_demo_request(req, BadInputService())
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "Extraction failed: url must use http or https" in body


async def test_demo_falls_back_to_localhost_when_host_header_missing():
    service = DummyService()
    req = _make_request(headers=[(b"accept", b"text/html")])
    resp = await handle_demo_request(req, service)
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "http://localhost:8765/mcp" in body


async def test_demo_escapes_untrusted_payload_text():
    class EscapingService:
        async def search(self, query: str, max_results: int = 5):
            return {
                "status": "ok",
                "n": 1,
                "res": [
                    {
                        "t": "<script>alert(1)</script>",
                        "u": "https://example.org/?a=1&b=2",
                        "s": "<img src=x onerror=alert(1)>",
                        "p": "mock",
                    }
                ],
                "tok": 10,
            }

    req = _make_request(query_string=b"action=search&q=xss")
    resp = await handle_demo_request(req, EscapingService())
    body = resp.body.decode("utf-8")
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


async def test_assembled_middleware_rejects_unauthenticated_demo_actions():
    service = DummyService()
    service.calls = []

    original_search = service.search

    async def counted_search(*args, **kwargs):
        service.calls.append("search")
        return await original_search(*args, **kwargs)

    service.search = counted_search

    async def endpoint(scope, receive, send):
        request = Request(scope)
        response = await handle_demo_request(request, service)
        await response(scope, receive, send)

    app = _ApiKeyAuth(
        _RateLimit(endpoint, limit=1, window_s=60),
        ApiKeyRegistry({"alpha": "alpha-secret"}),
    )
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"action=search&q=private",
        "headers": [(b"accept", b"text/html"), (b"host", b"localhost:7860")],
        "client": ("127.0.0.1", 1234),
        "state": {},
    }
    await app(scope, receive, send)
    assert sent[0]["status"] == 401
    assert service.calls == []

    sent.clear()
    scope["headers"].append((b"authorization", b"Bearer alpha-secret"))
    await app(scope, receive, send)
    assert sent[0]["status"] == 200
    assert service.calls == ["search"]

    sent.clear()
    scope["query_string"] = b"action=search&q=again"
    await app(scope, receive, send)
    assert sent[0]["status"] == 429
    assert service.calls == ["search"]


if __name__ == "__main__":
    import asyncio

    async def _main():
        await test_demo_home_render()
        await test_demo_search_action()
        await test_demo_extract_action()
        await test_demo_research_action()
        await test_demo_error_resilience()
        print("ALL 5 DEMO TESTS PASSED")

    asyncio.run(_main())
