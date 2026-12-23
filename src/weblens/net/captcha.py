"""Bot-block detection and pluggable captcha solving hooks.

Detection is conservative: a response is only flagged as blocked when the
status code and body fingerprints strongly suggest an anti-bot gate.  The
``BotBlockDetector`` returns ``(blocked, block_type)`` where ``block_type`` is
one of ``cloudflare``, ``datadome``, ``generic`` or ``None``.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

BlockType = Literal["cloudflare", "datadome", "generic"]

_CLOUDFLARE_TITLE = re.compile(
    r"(?:Just a moment\.\.\.?|Checking your browser|Before you continue|Verify you are human|DDoS-Guard)",
    re.I,
)
_CLOUDFLARE_KEYWORDS = {
    "cf-challenge",
    "cf-ray",
    "cloudflare",
    "__cf_bm",
    "turnstile",
    "challenge-platform",
}

_DATADOME_MARKERS = {
    "datadome",
    "ddban",
    "dd_cookie",
    "DataDome",
    "geo.captcha-delivery.com",
}

_DATADOME_TITLE = re.compile(r"(?:Access to this page has been denied|Protected by DataDome)", re.I)

_BOT_BODY_HINTS = {
    "captcha",
    "robot",
    "are you human",
    "verify you are human",
    "security check",
    "blocked",
    "please enable javascript",
    "enable cookies",
}


def _get_text(response: httpx.Response | None, text: str | None) -> str:
    if text is not None:
        return text
    if response is None:
        return ""
    try:
        return response.text
    except Exception:
        return ""


@dataclass
class BlockDetection:
    """Result of ``BotBlockDetector.detect`` for easy unpacking."""

    blocked: bool
    block_type: BlockType | None
    confidence: float = 0.0


class BotBlockDetector:
    """Detect Cloudflare, DataDome and generic bot-block pages."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled

    def detect(
        self,
        response: httpx.Response | None = None,
        text: str | None = None,
    ) -> tuple[bool, BlockType | None]:
        if not self.enabled:
            return False, None
        body = _get_text(response, text)
        status = response.status_code if response is not None else 0
        if not body and status == 0:
            return False, None

        # Special-case Cloudflare / DataDome on likely status codes first.
        if status in (403, 429, 503, 200) or status == 0:
            if self._is_cloudflare(response, body):
                return True, "cloudflare"
            if self._is_datadome(response, body):
                return True, "datadome"
        if self._is_generic_block(status, body):
            return True, "generic"
        return False, None

    def _is_cloudflare(self, response: httpx.Response | None, body: str) -> bool:
        if response is not None:
            headers = response.headers
            server = headers.get("server", "").lower()
            cf_ray = headers.get("cf-ray") or ""
            if "cloudflare" in server or cf_ray:
                return True
            if any(kw in body.lower() for kw in _CLOUDFLARE_KEYWORDS):
                return True
        if _CLOUDFLARE_TITLE.search(body):
            return True
        return False

    def _is_datadome(self, response: httpx.Response | None, body: str) -> bool:
        lowered = body.lower()
        if any(marker in lowered for marker in _DATADOME_MARKERS):
            return True
        headers = response.headers if response is not None else {}
        if "x-datadome" in headers or "x-dd" in str(headers.get("server", "")).lower():
            return True
        if _DATADOME_TITLE.search(body):
            return True
        return False

    def _is_generic_block(self, status: int, body: str) -> bool:
        lowered = body.lower()
        # Require a textual signal on top of a suspicious status.
        if status in (403, 429) and any(hint in lowered for hint in _BOT_BODY_HINTS):
            return True
        # 401/407 with explicit bot/captcha wording is also a block.
        if status in (401, 407) and "captcha" in lowered:
            return True
        return False


@runtime_checkable
class SolverHook(Protocol):
    """Pluggable captcha solver contract.

    A solver receives the original request context and must return either a
    working set of cookies/headers or ``None`` if it cannot bypass the gate.
    """

    async def solve(
        self,
        *,
        url: str,
        headers: dict[str, str],
        block_type: BlockType,
        proxy: str | None = None,
    ) -> dict[str, Any] | None:
        ...


@dataclass
class SolverRegistry:
    """Resolve a dotted path to a ``SolverHook`` callable at import time.

    Unconfigured or unimportable hooks are treated as no-ops (return ``None``).
    """

    hook_path: str | None = None
    _hook: SolverHook | None = None
    _loaded: bool = False

    def __post_init__(self) -> None:
        self._load()

    def _load(self) -> None:
        if self._loaded or not self.hook_path:
            return
        try:
            module_name, attr_name = self.hook_path.rsplit(".", 1)
            module = importlib.import_module(module_name)
            hook = getattr(module, attr_name)
            if isinstance(hook, type):
                hook = hook()
            if isinstance(hook, SolverHook):
                self._hook = hook
        except Exception:
            self._hook = None
        finally:
            self._loaded = True

    def is_configured(self) -> bool:
        self._load()
        return self._hook is not None

    async def solve(
        self,
        *,
        url: str,
        headers: dict[str, str],
        block_type: BlockType,
        proxy: str | None = None,
    ) -> dict[str, Any] | None:
        self._load()
        if self._hook is None:
            return None
        try:
            return await self._hook.solve(
                url=url,
                headers=headers,
                block_type=block_type,
                proxy=proxy,
            )
        except Exception:
            return None
