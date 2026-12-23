"""Opt-in interactive browsing, isolated from request-scoped rendering."""

from .dashboard import create_dashboard, create_test_dashboard, dashboard_routes
from .decision import (
    CallableProvider,
    Decision,
    DecisionContext,
    DecisionProvider,
    ScriptedProvider,
    run_decision_loop,
)
from .engine import ActionKind, BrowserEngine, FakeBrowserEngine, VerificationPredicate
from .journal import TaskJournal
from .redaction import REDACTED, is_secret_element, redact_url
from .runtime import ActionResult, BrowserRuntime, PreparedAction

__all__ = [
    "REDACTED",
    "ActionResult",
    "ActionKind",
    "BrowserEngine",
    "BrowserRuntime",
    "CallableProvider",
    "Decision",
    "DecisionContext",
    "DecisionProvider",
    "FakeBrowserEngine",
    "PreparedAction",
    "ScriptedProvider",
    "TaskJournal",
    "VerificationPredicate",
    "create_dashboard",
    "create_test_dashboard",
    "dashboard_routes",
    "is_secret_element",
    "redact_url",
    "run_decision_loop",
]
