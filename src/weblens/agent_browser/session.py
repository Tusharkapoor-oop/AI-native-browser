"""Browser sessions: one governed, budgeted, inspectable page context.

A session owns exactly one driver instance, one policy, and one evidence log.
Every public method returns a typed model, never a raw DOM string, and every
action passes the policy gate before it reaches the driver. This is the layer
the MCP tools and the autonomous goal runner both sit on.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

from ..config import Settings
from ..errors import BlockedURLError, WebLensError
from .drivers import BrowserDriver, DriverUnavailable, open_driver
from .models import ActionResult, BrowserSessionState, NetworkEntry, PageSnapshot
from .policy import ActionPolicy

_MAX_EVIDENCE = 12


class BrowserSession:
    def __init__(
        self,
        session_id: str,
        settings: Settings,
        fetcher: Any,
        policy: ActionPolicy,
        *,
        prefer_browser: bool = True,
    ):
        self.session_id = session_id
        self.s = settings
        self.fetcher = fetcher
        self.policy = policy
        self._prefer_browser = prefer_browser
        self._driver: BrowserDriver | None = None
        self._lock = asyncio.Lock()
        self._started_at = time.monotonic()
        self._history: list[dict[str, Any]] = []
        self._evidence: list[dict[str, Any]] = []
        self._url = ""
        self._closed = False

    async def _ensure(self) -> BrowserDriver:
        if self._driver is not None:
            return self._driver
        async with self._lock:
            if self._driver is None:
                self._driver = await open_driver(
                    self.s,
                    self.fetcher,
                    self.policy,
                    prefer_browser=self._prefer_browser,
                )
        return self._driver

    @property
    def backend(self) -> str:
        return self._driver.name if self._driver is not None else "unopened"

    @property
    def rendered(self) -> bool:
        return bool(self._driver and self._driver.rendered)

    @property
    def requests(self) -> list[NetworkEntry]:
        return self._driver.requests if self._driver is not None else []

    def state(self) -> BrowserSessionState:
        tabs = 1
        if self._driver is not None:
            with contextlib.suppress(Exception):
                tabs = max(1, len(self._driver.tabs()))
        return BrowserSessionState(
            session_id=self.session_id,
            url=self._url,
            tabs=tabs,
            headless=True,
            rendered=self.rendered,
            allowed_domains=list(self.policy.allowed_domains),
            age_s=round(time.monotonic() - self._started_at, 2),
            requests=len(self.requests),
        )

    async def navigate(self, url: str, *, max_tokens: int = 1200, wait_ms: int = 0) -> ActionResult:
        decision = self.policy.check_url(url)
        if not decision.allowed:
            raise BlockedURLError(f"navigation blocked: {decision.reason}")
        driver = await self._ensure()
        try:
            snapshot, final = await driver.goto(url, wait_ms=wait_ms)
        except DriverUnavailable as exc:
            return self._failed("navigate", url, str(exc))
        self._url = final
        snapshot = await self._refit(snapshot, max_tokens)
        self._record("navigate", url, True, final)
        return ActionResult(
            action="navigate",
            url=final,
            title=snapshot.title,
            status=snapshot.status,
            snapshot=snapshot,
            console_errors=self._console_errors(),
        )

    async def snapshot(self, *, max_tokens: int = 1200) -> PageSnapshot:
        if self._driver is None:
            raise WebLensError("no page is open; call navigate first", code=None)  # type: ignore[arg-type]
        snap = await self._driver.snapshot(max_tokens=max_tokens)
        return snap

    async def act(self, action: str, **kwargs: Any) -> ActionResult:
        """Run one action after the policy gate."""
        base = action.split(":", 1)[0].strip().lower()
        target_name = str(kwargs.get("name") or "")
        target_href = str(kwargs.get("href") or "")
        input_type = str(kwargs.get("input_type") or "")
        decision = self.policy.check_action(
            base,
            target_name=target_name,
            target_href=target_href,
            input_type=input_type,
        )
        if not decision.allowed:
            raise BlockedURLError(f"action blocked: {decision.reason}")
        if decision.requires_approval and not self.policy.allow_mutation:
            return ActionResult(
                action=base,  # type: ignore[arg-type]
                ok=False,
                detail=(
                    "This action changes remote state (submit/buy/delete/send). "
                    "Set allow_mutation=true for the session to permit it."
                ),
                warnings=["mutation_requires_approval"],
            )
        url = str(kwargs.get("url") or "")
        if base == "navigate" and not url:
            return self._failed("navigate", self._url, "navigate requires a url")
        if base == "navigate":
            return await self.navigate(url, max_tokens=int(kwargs.get("max_tokens") or 1200))

        driver = await self._ensure()
        max_tokens = int(kwargs.pop("max_tokens", 1200) or 1200)
        try:
            result = await driver.act(base, **kwargs)
        except DriverUnavailable as exc:
            return self._failed(base, self._url, str(exc))
        except Exception as exc:  # driver-level failure must not crash the session
            return self._failed(base, self._url, f"{type(exc).__name__}: {exc}")
        if result.snapshot is not None:
            result.snapshot = await self._refit(result.snapshot, max_tokens)
        self._url = result.url or self._url
        self._record(base, str(kwargs.get("ref") or kwargs.get("selector") or url), result.ok, self._url)
        result.console_errors = self._console_errors()
        return result

    async def _refit(self, snapshot: PageSnapshot, max_tokens: int) -> PageSnapshot:
        """Rebuild a snapshot at a caller-supplied budget when it differs."""
        if max_tokens <= 0 or snapshot.tokens <= max_tokens:
            return snapshot
        with contextlib.suppress(Exception):
            return await self._driver.snapshot(max_tokens=max_tokens)  # type: ignore[union-attr]
        return snapshot

    def _console_errors(self) -> list[str]:
        driver = self._driver
        console = getattr(driver, "_console", None)
        return list(console or [])[-5:]

    def _record(self, action: str, target: str, ok: bool, url: str) -> None:
        self._history.append({"action": action, "target": target[:200], "ok": ok, "url": url})
        del self._history[:-50]

    def _failed(self, action: str, url: str, detail: str) -> ActionResult:
        return ActionResult(action=action, ok=False, detail=detail, url=url)  # type: ignore[arg-type]

    def add_evidence(self, snapshot: PageSnapshot, *, query: str = "", limit: int = 3) -> None:
        """Store the most relevant passages of the current page as evidence."""
        if not snapshot.text:
            return
        passages = _rank_passages(snapshot.text, query, limit=limit)
        for passage in passages:
            if len(self._evidence) >= _MAX_EVIDENCE:
                self._evidence.pop(0)
            self._evidence.append(
                {
                    "url": snapshot.url,
                    "title": snapshot.title,
                    "text": passage,
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )

    @property
    def evidence(self) -> list[dict[str, Any]]:
        return list(self._evidence)

    @property
    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._driver is not None:
            with contextlib.suppress(Exception):
                await self._driver.close()
            self._driver = None


def _rank_passages(text: str, query: str, *, limit: int = 3, window: int = 420) -> list[str]:
    """Pick the sentences that best cover the query terms."""
    from ..lexical import query_terms

    terms, _ = query_terms(query or "")
    keys = [t for t in terms if len(t) > 2]
    sentences = [s.strip() for s in _split_sentences(text) if s.strip()]
    if not sentences:
        return []
    scored: list[tuple[int, int, str]] = []
    for idx, sentence in enumerate(sentences):
        low = sentence.lower()
        score = sum(1 for t in keys if t in low) if keys else 0
        scored.append((score, -idx, sentence))
    scored.sort(reverse=True)
    out: list[str] = []
    for _, _neg_idx, sentence in scored[:limit]:
        clipped = sentence[:window].strip()
        if clipped and clipped not in out:
            out.append(clipped)
    return out


def _split_sentences(text: str) -> list[str]:
    import re

    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p for p in parts if p]
