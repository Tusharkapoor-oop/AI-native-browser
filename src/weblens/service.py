"""Application service: one object that composes every subsystem.

The MCP server and CLI are thin adapters over this module. Every public method
returns a compact JSON-ready dict with a stable ``status`` field.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import platform
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .cache import Cache, build_cache
from .config import Settings, get_settings
from .crawl.crawler import CrawlOutcome, MapOutcome, SiteCrawler
from .errors import ErrCode, WebLensError, resolve_budget
from .extract import ExtractionService
from .metrics import METRICS
from .net import SafeFetcher
from .research import ResearchEngine, SynthesisEngine
from .search import SearchRouter
from .search.options import SearchOptions
from .search.render import render
from .search.router import SEARCH_BUDGETS
from .tokens import TOKENIZER_NAME, count_json_tokens, count_tokens

log = logging.getLogger("weblens")


_MD_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_EMPH = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_MD_RULE = re.compile(r"^\s{0,3}(?:[-*_]\s*){3,}$", re.MULTILINE)
_MD_FENCE = re.compile(r"^\s*```[^\n]*$", re.MULTILINE)
_MD_BULLET = re.compile(r"^\s{0,3}[-*+]\s+", re.MULTILINE)
_MD_QUOTE = re.compile(r"^\s{0,3}>\s?", re.MULTILINE)
_MD_CODE_TICK = re.compile(r"`+([^`]*)`+")


def _markdown_to_text(markdown: str) -> str:
    """Flatten markdown to plain text without losing the words.

    This is intentionally conservative: it strips syntax and keeps every word,
    because the caller asked for plain text, not for a summarised or truncated
    document. Fenced blocks keep their body, headings keep their text, links keep
    their label (plus the target when the label alone would lose the reference),
    and list/quote markers are removed.
    """
    if not markdown:
        return ""
    text = markdown.replace("\r\n", "\n").replace("\r", "\n")
    # Fenced code fences disappear; the code inside is content, so keep it.
    text = _MD_FENCE.sub("", text)
    text = _MD_RULE.sub("", text)
    # Images lose their alt text entirely only if it is empty; otherwise keep it.
    text = _MD_IMAGE.sub(lambda m: f"[image: {m.group(1)}]" if m.group(1) else "", text)

    # [label](url) -> "label (url)" so a citation target is not silently dropped.
    def _link(m: re.Match[str]) -> str:
        label, target = m.group(1), m.group(2)
        if not label or label == target:
            return target
        return f"{label} ({target})"

    text = _MD_LINK.sub(_link, text)
    text = _MD_HEADING.sub("", text)
    text = _MD_QUOTE.sub("", text)
    text = _MD_BULLET.sub("", text)
    text = _MD_EMPH.sub(lambda m: m.group(2), text)
    text = _MD_CODE_TICK.sub(lambda m: m.group(1), text)
    # Collapse the blank-line padding markdown uses between blocks.
    lines = [ln.rstrip() for ln in text.split("\n")]
    out: list[str] = []
    blank = False
    for ln in lines:
        if ln.strip():
            out.append(ln)
            blank = False
        elif not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip()


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]).rstrip(" ,;:") + "…"


_CHROMIUM_EXECUTABLES = frozenset({"chrome.exe", "chrome", "headless_shell.exe", "headless_shell", "Chromium"})


def _playwright_browser_roots() -> list[Path]:
    """Directories where Playwright keeps downloaded browsers, best-effort."""
    import os

    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override:
        return [Path(override)]
    if sys.platform.startswith("win"):
        local = os.environ.get("LOCALAPPDATA")
        return [Path(local) / "ms-playwright"] if local else []
    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Caches" / "ms-playwright"]
    return [Path.home() / ".cache" / "ms-playwright"]


def _chromium_executable_available() -> bool:
    """Return True when a Playwright Chromium build is present on disk.

    This never launches a browser. ``False`` means "not found where Playwright
    looks", which is exactly the condition the operator needs to fix with
    ``playwright install chromium`` or ``PLAYWRIGHT_BROWSERS_PATH``.
    """
    for root in _playwright_browser_roots():
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if not child.is_dir() or not child.name.startswith("chromium"):
                continue
            for candidate in child.rglob("*"):
                if candidate.is_file() and candidate.name in _CHROMIUM_EXECUTABLES:
                    return True
    return False


def _provider_health(router: Any) -> dict[str, Any]:
    """Snapshot of in-process provider cooldown state without touching the network."""
    cooldown = getattr(router, "_provider_cooldown_until", None)
    failures = getattr(router, "_provider_failures", None)
    now = time.monotonic()
    cooling = sorted(name for name, until in (cooldown or {}).items() if until > now)
    return {
        "cooling_down": cooling,
        "failure_counts": {name: int(count) for name, count in (failures or {}).items() if count},
    }


class WebLens:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        self.s.ensure_dirs()
        self.cache: Cache = build_cache(self.s)  # type: ignore[assignment]
        self.fetcher = SafeFetcher(self.s, self.cache)
        self.router = SearchRouter(self.s, self.fetcher)
        self.extractor = ExtractionService(self.s, self.fetcher, self.cache)
        self.crawler = SiteCrawler(self.s, self.fetcher, self.extractor)
        self.research = ResearchEngine(self.s, self.router, self.extractor)
        # The interactive browser is composed lazily, and only when the
        # opt-in flag is on. Two reasons it is not built in ``__init__``:
        # the driver import is optional (``playwright`` lives in the
        # ``browser`` extra), and a process that never browses should never
        # hold a browser driver or a live-session registry. The MCP layer and
        # the dashboard both read the same instance through these
        # properties, so there is exactly one runtime per service.
        self._browser_runtime: Any = None
        self._browser_runner: Any = None

    @property
    def browser_runtime(self) -> Any:
        """The shared :class:`BrowserRuntime`, or ``None`` when disabled."""
        if not getattr(self.s, "browser_agent_enabled", False):
            return None
        runtime = getattr(self, "_browser_runtime", None)
        if runtime is None:
            from .browser.runtime import BrowserRuntime

            runtime = BrowserRuntime(self.s)
            self._browser_runtime = runtime
        elif getattr(runtime, "_closed", False):
            # The service was closed. Handing back a shut-down runtime would
            # let a caller believe it still has a live browser; returning
            # ``None`` says there is none, which is true.
            return None
        return runtime

    @property
    def browser_runner(self) -> Any:
        """The shared :class:`GoalRunner`, or ``None`` when disabled."""
        if not getattr(self.s, "browser_agent_enabled", False):
            return None
        runner = getattr(self, "_browser_runner", None)
        if runner is None:
            from .browser.jobs import GoalRunner

            runtime = self.browser_runtime
            if runtime is None:
                return None
            runner = GoalRunner(self.s, runtime)
            self._browser_runner = runner
        return runner

    async def close(self) -> None:
        runner = getattr(self, "_browser_runner", None)
        if runner is not None:
            shutdown = getattr(runner, "shutdown", None)
            if shutdown is not None:
                await shutdown()
        browser = getattr(self, "_browser_runtime", None)
        if browser is not None:
            await browser.shutdown()
        # The reference is kept so a caller can observe that the runtime was
        # shut down. ``browser_runtime`` is a property, so a later access
        # would hand back a closed runtime; the property must therefore
        # refuse to resurrect one.
        self._browser_runner = None
        await self.extractor.close()
        await self.fetcher.close()
        aclose = getattr(self.cache, "aclose", None)
        if aclose is not None:
            await aclose()
        else:
            self.cache.close()

    async def prewarm(self) -> None:
        """Warm configured provider connections and a local embedder, best-effort.

        Startup must never fail because a provider is offline or optional hybrid
        dependencies are absent. Probes are tiny, uncached HEAD requests through
        the existing SSRF-safe client and use no provider credentials. Local
        tokenizer initialization is included so the first search does not pay a
        large lazy-loading cost outside the router's measured provider time.
        """
        if not self.s.prewarm_enabled:
            return
        provider_hosts = {
            "ddg": "https://lite.duckduckgo.com",
            "brave": "https://api.search.brave.com",
            "tavily": "https://api.tavily.com",
            "bing": "https://www.bing.com",
            "yahoo": "https://search.yahoo.com",
            "mwmbl": "https://api.mwmbl.org",
            "wikipedia": "https://en.wikipedia.org",
            "stackexchange": "https://api.stackexchange.com",
        }
        urls = [
            provider_hosts[str(getattr(p, "name", ""))]
            for p in [*self.router._providers, *self.router._supplements]
            if getattr(p, "name", None) in provider_hosts
        ]
        # Yahoo races its US and Japanese edges; both origins need a warm
        # connection or the Japanese edge pays DNS/TLS inside the first query.
        if any(getattr(p, "name", None) == "yahoo" for p in [*self.router._providers, *self.router._supplements]):
            urls.append("https://search.yahoo.co.jp")
        urls.extend(
            f"{getattr(p, 'base', '')}/"
            for p in [*self.router._providers, *self.router._supplements]
            if getattr(p, "name", None) == "searxng"
        )

        async def warm(url: str) -> None:
            try:
                await self.fetcher.fetch(
                    url,
                    method="HEAD",
                    headers={"Accept": "*/*"},
                    max_bytes=1,
                    max_redirects=0,
                    timeout_s=min(2.0, self.s.connect_timeout_s),
                    use_cache=False,
                )
            except Exception as exc:
                log.debug("prewarm probe failed for %s: %s", urlsplit(url).hostname, type(exc).__name__)

        async def warm_tokenizer() -> None:
            try:
                # Encoding-data loading can take hundreds of milliseconds. Keep
                # that one-time initialization off the request deadline's tail.
                await asyncio.to_thread(count_tokens, "warmup")
            except Exception as exc:
                log.debug("tokenizer prewarm skipped: %s", type(exc).__name__)

        async def warm_embedder() -> None:
            try:
                # Loading a local model in a background thread warms optional
                # hybrid dependencies without blocking startup's event loop.
                from .apps.embeddings import build_default_embedder

                embedder = build_default_embedder(self.s)
                if embedder is not None:
                    await asyncio.to_thread(embedder.encode, ["warmup"])
            except Exception as exc:
                log.debug("optional embedder prewarm skipped: %s", type(exc).__name__)

        await asyncio.gather(
            *(warm(url) for url in sorted(set(urls))),
            warm_embedder(),
            warm_tokenizer(),
            return_exceptions=True,
        )

    # -- error boundary --------------------------------------------------
    async def _guard(self, coro) -> dict[str, Any]:
        try:
            return await coro
        except WebLensError as e:
            return e.as_dict()
        except TimeoutError:
            return {
                "status": "error",
                "err": str(ErrCode.TIMEOUT),
                "msg": "operation deadline exceeded",
                "retry": True,
            }
        except Exception as e:  # never let a tool crash the transport
            log.exception("unhandled service error")
            if self.s.log_level.upper() == "DEBUG":
                import traceback

                traceback.print_exc(file=sys.stderr)
            return {
                "status": "error",
                "err": str(ErrCode.INTERNAL),
                # Never echo str(exc) to the caller: it can embed internal URLs,
                # filesystem paths or provider configuration. The full error is
                # already logged server-side.
                "msg": f"{type(e).__name__}: internal error",
                "retry": False,
            }

    async def _enrich_search_snippets(
        self,
        hits: list,
        *,
        query: str,
        budget: int,
        deadline: float | None = None,
    ) -> None:
        """Replace short provider blurbs with a relevant passage from the page.

        Search is usually the first tool an agent calls. Provider snippets are
        often too short to answer the question, forcing a second extract call
        for every result. Enriching only the first few results keeps latency
        bounded while making the returned evidence materially more useful.
        Failure is always non-fatal: the original provider snippet remains.
        """
        top = int(getattr(self.s, "search_enrich_top", 0) or 0)
        extractor = getattr(self, "extractor", None)
        if not hits or top <= 0 or extractor is None or budget < 220:
            return
        if deadline is not None and time.perf_counter() >= deadline:
            return
        deadline_s: float | None = None
        if deadline is not None:
            deadline_s = max(0.001, deadline - time.perf_counter())
        timeout = float(getattr(self.s, "search_enrich_timeout_s", 2.5))
        if deadline_s is not None:
            timeout = min(timeout, deadline_s)
        terms = {t for t in re.findall(r"[a-z0-9]{3,}", query.lower())}

        async def one(hit) -> None:
            try:
                extracted = await asyncio.wait_for(
                    extractor.extract(
                        hit.url,
                        query=query,
                        max_tokens=500,
                        allow_browser=False,
                    ),
                    timeout=timeout,
                )
            except Exception:
                return
            passages = getattr(extracted, "passages", None) or []
            if not passages or getattr(extracted, "status", "") in {
                "error",
                "no_reliable_result",
            }:
                return

            def coverage(passage) -> int:
                text = (getattr(passage, "text", "") or "").lower()
                return sum(1 for term in terms if term in text)

            best = max(passages, key=coverage)
            text = " ".join((getattr(best, "text", "") or "").split())
            if len(text) < 40:
                return
            old = " ".join((hit.snippet or "").split())
            generic = not old or len(old) < 80 or hit.provider.startswith("official")
            if coverage(best) == 0 and not generic:
                return
            hit.snippet = text[:1200]
            title = " ".join((getattr(extracted, "title", "") or "").split())
            if title and hit.provider.startswith("official"):
                hit.title = title[:220]

        await asyncio.gather(*(one(hit) for hit in hits[:top]), return_exceptions=True)

    # -- search ----------------------------------------------------------
    async def search(
        self,
        query: str,
        *,
        max_results: int | None = None,
        freshness: str | None = None,
        domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        max_tokens: int | None = None,
        topic: str | None = None,
        time_range: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        budget_class: str | None = None,
        deadline_ms: int | None = None,
        response_format: str = "json",
    ) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            started = time.perf_counter()
            k = max(1, min(10, max_results or self.s.default_results))
            # Validate the Tavily-style controls *inside* the guarded coroutine so
            # they surface as the same error payload every other bad input does.
            # Building them outside would raise past ``_guard`` and turn a normal
            # validation failure into an MCP tool exception, which is both a
            # different shape and a worse experience for the caller.
            options = SearchOptions.build(
                topic=topic,
                time_range=time_range,
                start_date=start_date,
                end_date=end_date,
            )
            if not query or not query.strip():
                raise WebLensError("query must not be empty", code=ErrCode.BAD_INPUT)
            if response_format not in ("json", "markdown", "text"):
                raise WebLensError(
                    "response_format must be json, markdown or text",
                    code=ErrCode.BAD_INPUT,
                )
            if len(query) > 2000:
                raise WebLensError("query exceeds maximum allowed length of 2000 characters", code=ErrCode.BAD_INPUT)
            if freshness not in (None, "day", "week", "month", "year"):
                raise WebLensError("freshness must be day, week, month or year", code=ErrCode.BAD_INPUT)
            budget_name = budget_class or self.s.budget_class
            if budget_name not in (None, "fast", "balanced", "thorough"):
                raise WebLensError("budget_class must be fast, balanced or thorough", code=ErrCode.BAD_INPUT)
            if deadline_ms is not None and not 1 <= deadline_ms <= 60_000:
                raise WebLensError("deadline_ms must be between 1 and 60000", code=ErrCode.BAD_INPUT)
            budget = resolve_budget(max_tokens, self.s.max_search_tokens, minimum=120, maximum=2000)
            out = await self.router.search(
                query,
                k=k,
                freshness=freshness,
                domains=[d.strip() for d in (domains or []) if d.strip()][:10],
                exclude_domains=[d.strip() for d in (exclude_domains or []) if d.strip()][:10],
                options=options,
                budget_class=budget_name,
                deadline_ms=deadline_ms,
            )
            deadline = None
            if budget_name is not None or deadline_ms is not None:
                # Only explicit latency controls change legacy enrichment timing.
                # The same request start covers routing and optional extraction.
                deadline_s = self.s.search_deadline_s
                if budget_name is not None:
                    _, deadline_s = SEARCH_BUDGETS[budget_name]
                if deadline_ms is not None:
                    caller_deadline_s = deadline_ms / 1000
                    deadline_s = min(deadline_s, caller_deadline_s) if deadline_s > 0 else caller_deadline_s
                if deadline_s > 0:
                    deadline = started + deadline_s
            await self._enrich_search_snippets(
                out.hits,
                query=out.used_query,
                budget=budget,
                deadline=deadline,
            )
            payload: dict[str, Any] = {
                "status": out.status,
                "q": out.used_query,
                "n": 0,
                "res": [],
                "ms": int((time.perf_counter() - started) * 1000),
                "tok": 0,
            }
            if budget_name is not None:
                payload["budget"] = budget_name
            if out.providers:
                payload["prov"] = out.providers
            if out.failures:
                payload["fail"] = out.failures
            if out.warnings:
                payload["warn"] = list(dict.fromkeys(out.warnings))
            if options.explicit_window or options.topic != "general":
                # Echo the effective options: a caller must be able to tell a real
                # empty result from a filter that removed everything.
                payload["opts"] = options.summary()
            cut = False
            target = max(80, budget - 6)
            for h in out.hits:
                item: dict[str, Any] = {
                    "t": _clip(h.title, 180),
                    "u": h.url,
                    "s": _clip(h.snippet, 240),
                }
                if h.date:
                    item["d"] = h.date
                if h.provider:
                    item["p"] = h.provider
                trial = {**payload, "n": len(payload["res"]) + 1, "res": payload["res"] + [item]}
                if count_json_tokens({**trial, "tok": 0}) > target:
                    cut = True
                    break
                payload["res"].append(item)
            payload["n"] = len(payload["res"])
            if cut:
                payload["cut"] = True
            payload["tok"] = count_json_tokens({**payload, "tok": 0})
            while count_json_tokens(payload) > budget and payload["res"]:
                payload["res"].pop()
                payload["n"] = len(payload["res"])
                payload["cut"] = True
                payload["tok"] = count_json_tokens({**payload, "tok": 0})
            if cut and not payload["res"] and payload["status"] == "ok":
                payload["status"] = "partial"
                payload["warn"] = list(dict.fromkeys([*(payload.get("warn") or []), "budget_exhausted"]))
            # Process-wide latency histograms are diagnostics, not search results.
            # Injecting them unconditionally added ~670 tokens to EVERY search
            # response (far over the documented budget) while `n` was 0, so the
            # caller paid for server telemetry they never asked for. Gate on the
            # existing `enable_metrics` switch, which defaults to False.
            if getattr(self.s, "enable_metrics", False):
                payload["metrics"] = METRICS.as_dict()
            if response_format == "json":
                return payload
            body = render(payload, response_format)
            # The rendered body is deliberately not wrapped in the JSON payload:
            # the caller asked for text to put straight into a context window, and
            # a JSON envelope would re-introduce the quoting and escaping cost the
            # rendering exists to remove.
            rendered: dict[str, Any] = {
                "status": payload["status"],
                "fmt": response_format,
                "body": body,
                "n": payload["n"],
                "ms": payload["ms"],
                "tok": count_tokens(body),
                "tok_name": TOKENIZER_NAME,
            }
            if payload.get("warn"):
                rendered["warn"] = payload["warn"]
            return rendered

        return await self._guard(run())

    # -- extract ---------------------------------------------------------
    async def extract(
        self,
        url: str,
        *,
        query: str | None = None,
        max_tokens: int | None = None,
        full: bool = False,
        include_raw_content: bool = False,
        raw_format: str = "markdown",
    ) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            # ``include_raw_content`` is the Tavily-style convenience for "give me
            # the cleaned document, LLM-ready". It is implemented on top of the
            # existing ``full`` path rather than a second pipeline, so the token
            # budget, cache and injection scanning all still apply. Validation
            # lives inside the guarded coroutine so it returns the standard error
            # payload instead of raising past ``_guard``.
            if include_raw_content and raw_format not in ("markdown", "text"):
                raise WebLensError("raw_format must be 'markdown' or 'text'", code=ErrCode.BAD_INPUT)
            # Raw content is the full-document path. Use a separate name: assigning
            # to ``full`` here would make it a local and shadow the parameter
            # (UnboundLocalError), which is exactly the bug this replaced.
            want_full = full or include_raw_content
            out = await self.extractor.extract(
                url,
                query=query,
                max_tokens=max_tokens,
                full=want_full,
            )
            # Record the requested raw format before the payload is built so the
            # caller can tell markdown from plain text without guessing.
            out.raw_format = raw_format if include_raw_content else "markdown"
            if include_raw_content and raw_format == "text" and out.full_text:
                out.full_text = _markdown_to_text(out.full_text)
            payload = self.extractor.payload(out)
            if out.status == "error":
                payload["err"] = str(ErrCode.EXTRACT)
                payload["msg"] = "no extractable text (JavaScript-only, blocked or empty page)"
            return payload

        return await self._guard(run())

    # -- crawl / map -----------------------------------------------------
    async def crawl_site(
        self,
        url: str,
        *,
        mode: str = "map",
        max_pages: int = 10,
        max_depth: int = 2,
        query: str | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            if mode not in ("map", "crawl"):
                raise WebLensError("mode must be map or crawl", code=ErrCode.BAD_INPUT)
            if mode == "map":
                out: MapOutcome = await self.crawler.site_map(url, max_urls=max_pages, max_tokens=max_tokens)
                return self.crawler.map_payload(out)
            out_crawl: CrawlOutcome = await self.crawler.crawl(
                url,
                max_pages=max_pages,
                max_depth=max_depth,
                query=query,
                max_tokens=max_tokens,
            )
            return self.crawler.payload(out_crawl)

        return await self._guard(run())

    # -- research --------------------------------------------------------
    async def deep_research(
        self,
        query: str,
        *,
        max_tokens: int | None = None,
        max_searches: int = 4,
        max_pages: int = 6,
        iterations: int | None = None,
    ) -> dict[str, Any]:
        async def run() -> dict[str, Any]:
            if not query or not query.strip():
                raise WebLensError("query must not be empty", code=ErrCode.BAD_INPUT)
            if len(query) > 2000:
                raise WebLensError("query exceeds maximum allowed length of 2000 characters", code=ErrCode.BAD_INPUT)
            iters = max(1, min(12, iterations or self.s.research_max_iterations))
            out = await self.research.iterative_research(
                query,
                max_tokens=max_tokens,
                max_iterations=iters,
                max_searches_per_iteration=max_searches,
                max_pages_per_iteration=max_pages,
            )
            payload = self.research.payload(out)
            # Process-wide latency histograms are diagnostics, not search results.
            # Injecting them unconditionally added ~670 tokens to EVERY search
            # response (far over the documented budget) while `n` was 0, so the
            # caller paid for server telemetry they never asked for. Gate on the
            # existing `enable_metrics` switch, which defaults to False.
            if getattr(self.s, "enable_metrics", False):
                payload["metrics"] = METRICS.as_dict()
            payload["methodology"] = {
                "iterations": iters,
                "stop_reason": getattr(out, "metrics", {}).get("stop_reason") if hasattr(out, "metrics") else None,
            }
            return payload

        return await self._guard(run())

    async def synthesize(
        self,
        query: str,
        *,
        max_tokens: int | None = None,
        max_hops: int = 2,
        max_searches: int = 4,
        max_pages: int = 6,
    ) -> dict[str, Any]:
        """Test explicit hypotheses against collected evidence and resolve conflicts.

        This is deterministic and LLM-free: hypotheses are generated from the
        question, claims are classified as supporting/refuting by lexical
        stance rules, and contradictions are resolved by source tier, recency
        and independent-domain support. It never paraphrases a source.
        """

        async def run() -> dict[str, Any]:
            if not query or not query.strip():
                raise WebLensError("query must not be empty", code=ErrCode.BAD_INPUT)
            if len(query) > 2000:
                raise WebLensError(
                    "query exceeds maximum allowed length of 2000 characters",
                    code=ErrCode.BAD_INPUT,
                )
            engine = SynthesisEngine(self.research)
            out = await engine.run(
                query,
                max_tokens=max_tokens,
                max_hops=max_hops,
                max_searches=max_searches,
                max_pages=max_pages,
            )
            payload = out.payload()
            # Process-wide latency histograms are diagnostics, not search results.
            # Injecting them unconditionally added ~670 tokens to EVERY search
            # response (far over the documented budget) while `n` was 0, so the
            # caller paid for server telemetry they never asked for. Gate on the
            # existing `enable_metrics` switch, which defaults to False.
            if getattr(self.s, "enable_metrics", False):
                payload["metrics"] = METRICS.as_dict()
            # ``methodology`` and ``hops`` come from the synthesis engine, but
            # this facade must not crash if a future/alternative engine omits
            # them: metadata is supplementary, the payload is the contract. Use
            # getattr for both so an engine that only implements run()+payload()
            # still produces a valid response instead of internal_error.
            _methodology = getattr(out, "methodology", None) or {}
            _hops = getattr(out, "hops", None) or []
            payload["methodology"] = {
                "iterations": _methodology.get("iterations") if isinstance(_methodology, dict) else None,
                "stop_reason": (_hops[-1].get("stop") if _hops and isinstance(_hops[-1], dict) else "no_hops"),
            }
            return payload

        return await self._guard(run())

    # -- diagnostics -----------------------------------------------------
    async def doctor(self, *, live: bool = False) -> dict[str, Any]:
        has_playwright = importlib.util.find_spec("playwright") is not None
        chromium_ready = _chromium_executable_available() if has_playwright else False
        cache_stats_fn = getattr(self.cache, "stats_async", None)
        cache_stats = await cache_stats_fn() if cache_stats_fn is not None else self.cache.stats()
        browser_agent: dict[str, Any] = {
            "enabled": self.s.browser_agent_enabled,
            "dashboard_enabled": self.s.browser_dashboard_enabled,
            "playwright_installed": has_playwright,
            "chromium_available": chromium_ready,
            "handoff_enabled": self.s.browser_handoff_enabled,
        }
        backend_hint_wanted = str(getattr(self.s, "browser_backend", "chromium") or "chromium").lower() == "chromium"
        if self.s.browser_agent_enabled and backend_hint_wanted and not (has_playwright and chromium_ready):
            browser_agent["hint"] = (
                "run `weblens setup` to install Playwright + Chromium in one step (or: "
                "pip install 'ai-native-browser[browser]' then: playwright install chromium; or point "
                "PLAYWRIGHT_BROWSERS_PATH at an existing browser cache; or use "
                "WEBLENS_BROWSER_BACKEND=devtools with an installed Chrome/Edge, or 'native' for static pages)"
            )
        from .browser.agent import provider_environment
        from .browser.readiness import collect_browser_readiness

        llm: dict[str, Any] = dict(provider_environment())
        if not llm.get("configured"):
            llm["hint"] = (
                "optional: set WEBLENS_LLM_BASE_URL and WEBLENS_LLM_MODEL to let a local or hosted "
                "OpenAI-compatible model drive `weblens agent`"
            )
        browser_readiness = collect_browser_readiness(
            self.s,
            playwright_available=has_playwright,
            chromium_ready=chromium_ready,
        )
        engine_info = browser_readiness.get("engine", {})
        backend = str(engine_info.get("backend", "chromium"))
        if backend == "native":
            engine_ready = True
        elif backend == "cdp":
            engine_ready = bool(has_playwright and engine_info.get("cdp_url_valid"))
        elif backend == "devtools":
            engine_ready = bool(engine_info.get("browser_executable_found"))
        else:
            engine_ready = bool(has_playwright and chromium_ready)
        browser_available = bool(engine_ready and self.s.allow_browser)
        browser_agent_ok = not self.s.browser_agent_enabled or engine_ready
        browser_ok = not self.s.allow_browser or engine_ready
        browser_agent["backend"] = backend
        browser_agent["engine_ready"] = engine_ready
        if engine_ready:
            browser_agent.pop("hint", None)
        info: dict[str, Any] = {
            "ok": (
                bool(self.router.provider_names)
                and isinstance(cache_stats, dict)
                and browser_agent_ok
                and browser_ok
            ),
            "version": __version__,
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.release()}",
            "providers": self.router.provider_names,
            "provider_health": _provider_health(self.router),
            "unavailable": self.router.unavailable,
            "browser": browser_available,
            "browser_agent": browser_agent,
            "browser_readiness": browser_readiness,
            "llm": llm,
            "http": {
                "host": self.s.http_host,
                "port": self.s.http_port,
                "auth_configured": bool(self.s.http_token or self.s.api_key_map),
                "api_key_tenants": len(self.s.api_key_map),
                "rate_limit_per_minute": self.s.http_rate_limit_per_minute,
                "auth_failure_limit_per_minute": self.s.http_auth_failure_limit_per_minute,
                "trust_proxy_headers": self.s.trust_proxy_headers,
            },
            "cache": cache_stats,
            "cache_dir": str(self.s.cache_dir),
            "tokenizer": TOKENIZER_NAME,
            "budgets": {
                "search": self.s.max_search_tokens,
                "extract": self.s.max_extract_tokens,
                "research": self.s.max_research_tokens,
            },
        }
        if live:
            t0 = time.perf_counter()
            res = await self.search("python asyncio", max_results=1)
            info["live"] = {
                "status": res.get("status"),
                "ms": int((time.perf_counter() - t0) * 1000),
                "providers": res.get("prov", []),
                "error": res.get("err"),
            }
            if res.get("status") == "error":
                info["ok"] = False
        return info
