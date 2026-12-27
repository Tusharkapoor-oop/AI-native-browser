"""Opt-in interactive browsing, isolated from request-scoped rendering."""

from .adblock import AdBlocker, cosmetic_init_script
from .dashboard import create_dashboard, create_test_dashboard, dashboard_routes
from .decision import (
    CallableProvider,
    Decision,
    DecisionContext,
    DecisionProvider,
    ScriptedProvider,
    run_decision_loop,
)
from .engine import (
    ActionKind,
    BrowserEngine,
    FakeBrowserEngine,
    VerificationPredicate,
    build_browser_adapter,
)
from .journal import TaskJournal
from .providers import (
    OpenAICompatibleProvider,
    build_decision_messages,
    parse_decision_json,
    parse_final_answer,
)
from .readiness import collect_browser_readiness
from .redaction import REDACTED, is_secret_element, redact_url
from .runtime import ActionResult, BrowserRuntime, PreparedAction

__all__ = [
    "REDACTED",
    "ActionResult",
    "ActionKind",
    "AdBlocker",
    "BrowserEngine",
    "BrowserRuntime",
    "CallableProvider",
    "Decision",
    "DecisionContext",
    "DecisionProvider",
    "FakeBrowserEngine",
    "OpenAICompatibleProvider",
    "PreparedAction",
    "ScriptedProvider",
    "TaskJournal",
    "VerificationPredicate",
    "build_browser_adapter",
    "build_decision_messages",
    "collect_browser_readiness",
    "cosmetic_init_script",
    "create_dashboard",
    "create_test_dashboard",
    "dashboard_routes",
    "is_secret_element",
    "parse_decision_json",
    "parse_final_answer",
    "redact_url",
    "run_decision_loop",
]
