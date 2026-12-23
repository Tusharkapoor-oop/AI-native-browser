"""Opt-in agentic browser: one governed, headless session per agent task.

This package is independent of :mod:`weblens.extract.browser` and of the
existing extraction renderer. It exists so an agent can drive a real Chromium
through a scripted sequence of actions while every navigation still passes the
same egress policy the rest of the engine uses.

Importing this package must stay cheap and side-effect free:

* Playwright is imported lazily inside the driver, so ``import weblens`` works on
  a machine with the ``browser`` extra absent.
* No module-level network, no clock, no process spawn.
"""

from __future__ import annotations

from .extraction import ExtractionEngine, ExtractionResult
from .models import (
    ActionResult,
    BrowserSessionState,
    ElementRef,
    NetworkEntry,
    PageSnapshot,
)
from .policy import ActionPolicy, PolicyDecision
from .session import BrowserSession

__all__ = [
    "ActionResult",
    "ActionPolicy",
    "BrowserSession",
    "BrowserSessionState",
    "ElementRef",
    "ExtractionEngine",
    "ExtractionResult",
    "NetworkEntry",
    "PageSnapshot",
    "PolicyDecision",
]
