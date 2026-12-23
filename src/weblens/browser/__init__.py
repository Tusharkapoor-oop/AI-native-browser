"""Opt-in interactive browsing, isolated from request-scoped rendering."""

from .dashboard import create_dashboard, create_test_dashboard, dashboard_routes
from .engine import ActionKind, BrowserEngine, FakeBrowserEngine, VerificationPredicate
from .redaction import REDACTED, is_secret_element, redact_url
from .runtime import ActionResult, BrowserRuntime, PreparedAction

__all__ = [
    "REDACTED",
    "ActionResult",
    "ActionKind",
    "BrowserEngine",
    "BrowserRuntime",
    "FakeBrowserEngine",
    "PreparedAction",
    "VerificationPredicate",
    "create_dashboard",
    "create_test_dashboard",
    "dashboard_routes",
    "is_secret_element",
    "redact_url",
]
