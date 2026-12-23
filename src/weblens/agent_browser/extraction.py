"""Extraction result container used by the agentic browser.

This module holds no page logic: :mod:`weblens.agent_browser.snapshot` owns
snapshot construction and :mod:`weblens.agent_browser.session` owns the policy
gate. What lives here is the small value object that pairs a snapshot with the
constraints it was produced under, so a caller can tell whether the snapshot
came from a mutating or approval-gated action.

``ExtractionEngine`` is the convenience entry point: it turns rendered HTML into
a :class:`PageSnapshot` through the same deterministic builder the driver uses,
so an offline call and a live one produce identical structure.
"""

from __future__ import annotations

from typing import Any

from .models import PageSnapshot
from .snapshot import build_snapshot

__all__ = [
    "ExtractionEngine",
    "ExtractionResult",
]


class ExtractionResult:
    """A snapshot plus the constraints it was produced under."""

    __slots__ = ("result", "mutating", "requires_approval", "max_pages")

    def __init__(
        self,
        result: PageSnapshot,
        *,
        mutating: bool = False,
        requires_approval: bool = False,
        max_pages: int | None = None,
    ):
        self.result = result
        self.mutating = mutating
        self.requires_approval = requires_approval
        self.max_pages = max_pages

    def as_dict(self) -> dict[str, Any]:
        snapshot = self.result
        payload = snapshot.model_dump() if hasattr(snapshot, "model_dump") else dict(snapshot)
        return {
            "result": payload,
            "mutating": self.mutating,
            "requires_approval": self.requires_approval,
            "max_pages": self.max_pages,
        }


class ExtractionEngine:
    """Deterministic HTML-to-snapshot extraction.

    Deliberately stateless: every call is a pure function of its arguments, so
    two engines configured the same way always agree.
    """

    def __init__(
        self,
        *,
        max_tokens: int = 1200,
        max_elements: int = 120,
        mutating: bool = False,
        requires_approval: bool = False,
    ):
        self.max_tokens = max_tokens
        self.max_elements = max_elements
        self.mutating = mutating
        self.requires_approval = requires_approval

    def extract(
        self,
        html: str,
        url: str = "about:blank",
        *,
        status: int = 200,
        rendered: bool = True,
    ) -> ExtractionResult:
        snapshot = build_snapshot(
            html,
            url,
            status=status,
            max_tokens=self.max_tokens,
            rendered=rendered,
        )
        if len(snapshot.elements) > self.max_elements:
            snapshot.elements = snapshot.elements[: self.max_elements]
        return ExtractionResult(
            snapshot,
            mutating=self.mutating,
            requires_approval=self.requires_approval,
            max_pages=None,
        )
