"""Typed models for the agentic browser surface.

Every structure here is deliberately compact and JSON-serialisable. The browser
is driven by a model, so the cost of describing a page and the correctness of
the description matter more than completeness: a snapshot names only
interactive and content-bearing elements, each with a stable reference the
model can act on.
"""

from __future__ import annotations

import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ElementRole = Literal[
    "link",
    "button",
    "textbox",
    "searchbox",
    "checkbox",
    "radio",
    "combobox",
    "listbox",
    "option",
    "tab",
    "menuitem",
    "heading",
    "text",
    "image",
    "form",
    "table",
    "dialog",
    "iframe",
    "other",
]

ActionKind = Literal[
    "navigate",
    "click",
    "type",
    "press",
    "select",
    "scroll",
    "hover",
    "wait",
    "back",
    "forward",
    "reload",
    "read",
    "submit",
    "extract",
    "screenshot",
    "tabs",
    "close_tab",
]


class ElementRef(BaseModel):
    """One actionable element in a snapshot."""

    model_config = ConfigDict(extra="forbid")

    ref: str = Field(description="Stable reference such as e12; use it to act on the element.")
    role: ElementRole = "other"
    name: str = Field(default="", description="Accessible name, label, or visible text.")
    value: str | None = Field(default=None, description="Current value for inputs and selects.")
    href: str | None = Field(default=None, description="Absolute target URL for links.")
    placeholder: str | None = Field(default=None, description="Placeholder text for inputs.")
    input_type: str | None = Field(default=None, description="HTML input type when known.")
    required: bool | None = Field(default=None, description="Whether the control is required.")
    checked: bool | None = Field(default=None, description="Checked state for checkboxes and radios.")
    disabled: bool | None = Field(default=None, description="Whether the control is disabled.")
    options: list[str] | None = Field(default=None, description="Choices for a select or listbox.")
    selector: str = Field(default="", description="CSS selector used as a stable fallback.")


class PageSnapshot(BaseModel):
    """A compact, model-readable view of the current page."""

    model_config = ConfigDict(extra="forbid")

    url: str = ""
    title: str = ""
    status: int | None = None
    kind: Literal["document", "app", "form", "search", "error", "blank"] = "document"
    headings: list[str] = Field(default_factory=list)
    text: str = Field(default="", description="Main readable text, truncated to the token budget.")
    elements: list[ElementRef] = Field(default_factory=list)
    forms: int = 0
    links: int = 0
    truncated: bool = False
    tokens: int = 0
    rendered: bool = Field(default=False, description="True when a real browser executed JavaScript.")
    warnings: list[str] = Field(default_factory=list)

    def element(self, ref: str) -> ElementRef | None:
        for item in self.elements:
            if item.ref == ref:
                return item
        return None


class ActionResult(BaseModel):
    """Outcome of one action, including a refreshed snapshot when relevant."""

    model_config = ConfigDict(extra="forbid")

    action: ActionKind
    ok: bool = True
    detail: str = ""
    url: str = ""
    title: str = ""
    status: int | None = None
    console_errors: list[str] = Field(default_factory=list)
    snapshot: PageSnapshot | None = None
    warnings: list[str] = Field(default_factory=list)

    def compact(self) -> dict[str, Any]:  # pragma: no cover - thin adapter
        return self.model_dump(exclude_none=True)


class NetworkEntry(BaseModel):
    """One captured request/response pair."""

    model_config = ConfigDict(extra="forbid")

    url: str
    method: str = "GET"
    status: int | None = None
    resource_type: str = ""
    ok: bool = True
    error: str | None = None
    ms: float | None = None


class BrowserGoalStep(BaseModel):
    """A single verified step in a multi-step goal run."""

    model_config = ConfigDict(extra="forbid")

    step: int
    action: ActionKind
    target: str = ""
    ok: bool = True
    url: str = ""
    detail: str = ""


class BrowserGoalResult(BaseModel):
    """Outcome of an autonomous goal run."""

    model_config = ConfigDict(extra="forbid")

    goal: str
    ok: bool = False
    status: str = "partial"
    steps: list[BrowserGoalStep] = Field(default_factory=list)
    snapshot: PageSnapshot | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    elapsed_ms: int = 0
    stopped_reason: str = ""


class BrowserSessionState(BaseModel):
    """Serialisable description of a live session for tool callers."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    url: str = ""
    title: str = ""
    tabs: int = 1
    headless: bool = True
    rendered: bool = False
    allowed_domains: list[str] = Field(default_factory=list)
    age_s: float = 0.0
    requests: int = 0


def _now_ms() -> int:  # pragma: no cover - trivial
    return int(time.time() * 1000)
