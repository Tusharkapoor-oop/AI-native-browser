"""Governed interactive browser runtime.

One ``BrowserRuntime`` owns every live browsing session for the process. It is
the only component allowed to touch an adapter, and it enforces the whole
policy surface in one place:

* **tenancy** - a session belongs to exactly one tenant; a caller never passes a
  tenant id, it is resolved from the authenticated context by the caller layer
* **lease** - every session hands out an unguessable lease; every operation must
  present it, so a leaked ``session_id`` alone is useless
* **domain allowlist** - a session is pinned to the domains it was created for
* **budgets** - navigation steps, dispatched actions, typed bytes and page text
  are all capped; exhaustion is a hard error, never a silent truncation
* **approval** - anything sensitive or consequential is prepared, hashed and
  held until an explicit approval id is presented, and that approval expires
* **freshness** - a prepared action is bound to the document generation it was
  prepared against; navigating away invalidates it as a stale element
* **verification** - an action is only ``ok`` when a post-condition was observed.
  Unobserved success is ``unverified``; a bot wall is ``blocked``.
* **handoff** - an operator holding the lease can pause the agent and take the
  page over manually (login, CAPTCHA, a sensitive confirmation), then resume.
  Pending actions and approvals are cleared on both transitions, the epoch
  advances, and resuming refuses a page that left the session allowlist.

The runtime never imports Playwright. It talks to a :class:`BrowserAdapter`, so
the entire lifecycle above is exercised deterministically by
``FakeBrowserEngine`` without a browser installed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from ..config import Settings
from ..errors import (
    BrowserActionExpired,
    BrowserActionRejected,
    BrowserBudgetExceeded,
    BrowserDisabled,
    BrowserDomainBlocked,
    BrowserInvalidLease,
    BrowserSessionClosed,
    BrowserStaleElement,
)
from ..net.ssrf import DestinationPolicy
from ..security.injection import scan_injection
from .adblock import strip_cosmetic_styles
from .engine import (
    ALWAYS_APPROVAL_ACTIONS,
    READ_ONLY_ACTIONS,
    ActionKind,
    BrowserAdapter,
    FakeBrowserEngine,
    PageObservation,
    VerificationPredicate,
    build_browser_adapter,
    is_mutating,
)
from .extract import ExtractionSchemaError, parse_schema, schema_summary
from .journal import TaskJournal
from .markdown import MarkdownError, html_to_markdown
from .pagemeta import (
    extract_forms,
    extract_jsonld,
    extract_links,
    extract_metadata,
    extract_tables,
    page_tree,
    select_html,
    tables_to_csv,
)
from .redaction import REDACTED, is_secret_element, redact_url

__all__ = [
    "ActionResult",
    "BrowserRuntime",
    "FakeBrowserEngine",
    "PreparedAction",
]


# --- results -------------------------------------------------------------------


@dataclass(slots=True)
class PreparedAction:
    """What ``prepare_action`` returns. ``action_hash`` is the only key that
    authorises dispatch; ``approval_id`` is required when the action is
    sensitive or consequential."""

    status: str
    action_hash: str
    kind: str
    node: str
    approval_id: str | None = None
    expiry: float | None = None
    preview: dict[str, Any] = field(default_factory=dict)
    requires_approval: bool = False
    document_id: str = ""
    generation: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "action_hash": self.action_hash,
            "kind": self.kind,
            "node": self.node,
            "approval_id": self.approval_id,
            "expiry": self.expiry,
            "preview": dict(self.preview),
            "requires_approval": self.requires_approval,
            "document_id": self.document_id,
            "generation": self.generation,
            "warnings": list(self.warnings),
        }


@dataclass(slots=True)
class ActionResult:
    """What ``execute_action`` returns. ``semantic_status`` is the honest state:
    ``ok`` (post-condition observed), ``unverified`` (dispatched, nothing
    proved) or ``blocked`` (bot wall / challenge)."""

    dispatched: bool
    verified: bool
    semantic_status: str
    kind: str = ""
    node: str = ""
    url: str = ""
    title: str = ""
    evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Prompt-injection signals seen on the document after dispatch. The action
    # itself may have succeeded (`ok`) while the page it landed on is trying to
    # hijack the agent reading the result - two different facts, both reported.
    injection: list[str] = field(default_factory=list)
    # Return value of an approved ``evaluate`` action, bounded to JSON-safe
    # data. Omitted from ``to_dict`` for every other kind.
    eval_result: Any = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "dispatched": self.dispatched,
            "verified": self.verified,
            "semantic_status": self.semantic_status,
            "kind": self.kind,
            "node": self.node,
            "url": self.url,
            "title": self.title,
            "evidence": list(self.evidence),
            "warnings": list(self.warnings),
            "injection": list(self.injection),
        }
        if self.eval_result is not None:
            payload["eval_result"] = self.eval_result
        return payload


# --- session -------------------------------------------------------------------


@dataclass(slots=True)
class _Prepared:
    """Server-side record of a prepared action. Never leaves the process."""

    action_hash: str
    kind: ActionKind
    node: str
    value: str
    sensitive: bool
    requires_approval: bool
    document_id: str
    generation: int
    approval_id: str | None
    expiry: float | None
    verification: VerificationPredicate | None
    created_at: float
    # The approval binding. Every field here is fixed at prepare time and
    # re-checked at execute time, so a ticket cannot be carried to another
    # page, another owner, another origin, or another expected outcome.
    lease_epoch: int = 0
    origin: str = ""
    verification_hash: str = ""
    # Content digest of the document the action was prepared against. A
    # generation counter only advances on navigation; a page that rewrites
    # its own DOM (a re-rendered form, a swapped button) keeps the same
    # document id and generation while meaning something different. Comparing
    # this digest before dispatch is what makes DOM drift stale.
    dom_hash: str = ""


@dataclass(slots=True)
class _Session:
    session_id: str
    tenant: str
    lease: str
    epoch: int
    page: Any
    allowed_domains: list[str]
    label: str = ""
    created_at: float = 0.0
    last_used: float = 0.0
    steps: int = 0
    actions: int = 0
    typed_bytes: int = 0
    pending: dict[str, _Prepared] = field(default_factory=dict)
    pending_approval: dict[str, Any] | None = None
    # Outcome of the last dispatched action on this session (bounded, no typed
    # value). It lets a resumed decision loop see what the operator approved
    # and executed before the model proposes the next step.
    last_action: dict[str, Any] | None = None
    # Active manual takeover: {handoff_id, reason, started_at, expires_at,
    # visible}. Present only while the agent is paused for a human operator.
    handoff: dict[str, Any] | None = None
    closed: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _byte_len(value: str) -> int:
    """Typed-bytes cost of a string.

    Measured in UTF-8 bytes, not code points: a 4096-character cap on emoji or
    CJK text is up to 16 KB of actual payload, and the budget exists to bound
    what crosses the wire.
    """
    return len((value or "").encode("utf-8", "surrogatepass"))


def _token_matches(expected: str, candidate: object) -> bool:
    """Constant-time string comparison that cannot raise.

    ``hmac.compare_digest`` raises ``TypeError`` when either argument is a
    ``str`` containing a non-ASCII character. Lease and approval tokens come
    straight from the caller, so one non-ASCII byte would turn a clean
    ``browser_lease_invalid`` rejection into an uncaught exception that the MCP
    layer then rewraps as a text error - losing the machine code and telling the
    attacker they hit an unexpected path. Comparing UTF-8 bytes keeps the
    comparison constant-time in content and makes it total.
    """
    left = str(expected or "").encode("utf-8", "surrogatepass")
    right = str(candidate or "").encode("utf-8", "surrogatepass")
    return hmac.compare_digest(left, right)


def _entry_host(entry: str) -> str:
    """Reduce one allowlist entry to a bare hostname.

    Mirrors ``engine._entry_host`` so a session created with ``example.com``
    and one created with ``https://example.com:8443/path`` produce the same
    stored allowlist and agree with the adapter's route handler.
    """
    raw = str(entry).strip().lower()
    if not raw:
        return ""
    candidate = raw if "://" in raw or raw.startswith("//") else "//" + raw
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        host = raw
    return host.lstrip(".").rstrip(".")


def _host_allowed(host: str, allowed: list[str]) -> bool:
    if not allowed:
        return True
    host = (host or "").lower().rstrip(".")
    for entry in allowed:
        entry_host = _entry_host(entry)
        if not entry_host:
            continue
        if host == entry_host or host.endswith("." + entry_host):
            return True
    return False


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _node_matches_element(node: str, element: dict[str, Any]) -> bool:
    """True when ``node`` (snapshot ref or selector) names ``element``."""
    needle = (node or "").strip()
    if not needle:
        return False
    for key in ("ref", "selector"):
        if str(element.get(key) or "").strip() == needle:
            return True
    element_id = str(element.get("id") or "").strip()
    return bool(element_id and needle == f"#{element_id}")


def _node_touches_secret(node: str, elements: list[dict[str, Any]]) -> bool:
    """True when typing into ``node`` would write into a secret field."""
    return any(is_secret_element(element) and _node_matches_element(node, element) for element in elements)


def _origin_of(url: str) -> str:
    """The scheme+host+port an action is bound to.

    An approval that is only tied to a document can be replayed against a
    different origin that happens to reuse the same node labels, so the
    origin travels with the ticket. A URL that cannot be parsed yields the
    empty string, which then fails to match at execute time and is rejected
    rather than silently accepted.
    """
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    host = (parts.hostname or "").lower().rstrip(".")
    if not parts.scheme or not host:
        return ""
    port = parts.port
    if port and port != (443 if parts.scheme == "https" else 80):
        return f"{parts.scheme}://{host}:{port}"
    return f"{parts.scheme}://{host}"


def _bounded_eval_result(page: Any, *, max_chars: int = 8000) -> Any:
    """Return the value produced by an approved ``evaluate`` action, safely.

    Playwright and the fake adapter stash the return value on the page object.
    Only JSON-safe data with bounded size is handed back; a value that cannot
    be serialised is described rather than embedded (it may be a live handle to
    the page).
    """
    raw = getattr(page, "_weblens_last_eval", None)
    if raw is None:
        raw = getattr(page, "last_eval", None)
    if raw is None:
        return None
    try:
        encoded = json.dumps(raw, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {"_unserialisable": type(raw).__name__}
    if len(encoded) > max_chars:
        return {"_truncated": True, "preview": encoded[:max_chars]}
    try:
        return json.loads(encoded)
    except ValueError:
        return {"_unserialisable": type(raw).__name__}


def _verification_hash(predicate: VerificationPredicate | None) -> str:
    """Hash of the expected post-condition.

    The predicate is part of the promise the approver is consenting to, so it
    is bound into the action hash. Changing what "success" means after the
    fact would otherwise be a way to turn a narrow consent into a broad one.
    """
    if predicate is None or predicate.is_empty():
        return ""
    return _digest(
        predicate.text_contains or "",
        predicate.url_contains or "",
        predicate.selector_present or "",
    )


_ACTIVITY_TEXT_LIMIT = 600
_ACTIVITY_EXCERPT_LIMIT = 400
_ACTIVITY_URL_LIMIT = 400

# Best-effort operator labels for what an action is doing. Display only: the
# label never influences approval, hashing or dispatch.
_ACTIVITY_INTENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("email", ("email", "e-mail", "mail", "gmail", "outlook", "inbox", "compose", "reply", "send")),
    ("application", ("apply", "application", "career", "jobs", "job", "resume", "cover letter")),
    ("sign-in", ("sign in", "sign-in", "login", "log in", "password")),
    ("purchase", ("pay", "payment", "checkout", "order", "buy", "purchase", "subscribe")),
)


def _activity_text(value: object, limit: int = _ACTIVITY_TEXT_LIMIT) -> str:
    """Strip control characters and cap one activity field.

    The feed is an operator convenience derived from the same data the
    observation and journal already bound; this keeps a hostile page from
    pushing terminal control sequences or unbounded strings into the UI.
    """
    text = "".join(ch for ch in str(value or "") if ch >= " " and ch != "\x7f")
    return text[:limit]


def _paragraph_count(value: object) -> int:
    """Count readable paragraph blocks so the feed can say what was read."""
    raw = str(value or "").strip()
    if not raw:
        return 0
    blocks = [block for block in re.split(r"\n\s*\n", raw) if block.strip()]
    if len(blocks) == 1 and "\n" in raw:
        blocks = [line for line in raw.splitlines() if line.strip()]
    return max(1, len(blocks))


def _action_intent(node: object, kind: object = "") -> str:
    """Best-effort label such as ``email`` or ``application`` for the feed."""
    haystack = f"{node or ''} {getattr(kind, 'value', kind) or ''}".lower()
    for label, words in _ACTIVITY_INTENT_KEYWORDS:
        if any(re.search(rf"\b{re.escape(word)}\b", haystack) for word in words):
            return label
    return ""


def _action_detail(kind: object, node: object = "", value: object = "", *, sensitive: bool = False) -> str:
    """One-line human description of a prepared/executed action.

    Sensitive values are never echoed: the detail names the target instead.
    """
    name = str(getattr(kind, "value", kind) or "").strip().lower()
    raw_value = "" if sensitive else _activity_text(value, 160).strip()
    label = _activity_text(node, 120).strip() or "(page)"
    if name == "scroll":
        try:
            pixels = int(raw_value or "800")
        except (TypeError, ValueError):
            return f"scroll {raw_value}" if raw_value else "scroll down 800 px"
        return f"scroll up {abs(pixels)} px" if pixels < 0 else f"scroll down {pixels} px"
    if name == "type":
        return f'typed "{raw_value}" into {label}' if raw_value else f"type into {label}"
    if name == "select":
        return f'select "{raw_value}" on {label}' if raw_value else f"select on {label}"
    if name == "press":
        return f"press {raw_value or 'Enter'}"
    if name == "wait":
        return f"wait {raw_value or '1000'} ms"
    if name in {"click", "submit", "hover"}:
        return f"{name} {label}"
    if name:
        return f"{name} {label}" if label != "(page)" else name
    return label


class BrowserRuntime:
    """Owns live sessions and enforces every browser policy boundary."""

    def __init__(
        self,
        settings: Settings,
        *,
        adapter: BrowserAdapter | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.s = settings
        self.adapter = adapter if adapter is not None else build_browser_adapter(settings)
        self._clock = clock or time.time
        # Every navigation passes this gate in the runtime itself. An adapter is
        # allowed to be naive; the runtime is not.
        self._policy = DestinationPolicy(settings)
        self._sessions: dict[tuple[str, str], _Session] = {}
        self._lock = asyncio.Lock()
        self._closed = False
        self._journal_required = bool(getattr(settings, "browser_journal_enabled", False))
        self._journal_error = ""
        self.journal: TaskJournal | None = None
        if self._journal_required:
            journal_path = str(getattr(settings, "browser_journal_path", "") or "").strip()
            if not journal_path:
                cache_dir = getattr(settings, "cache_dir", None)
                if cache_dir is not None:
                    journal_path = str(Path(cache_dir) / "browser_journal.jsonl")
            if journal_path:
                try:
                    self.journal = TaskJournal(
                        journal_path,
                        max_entries=int(getattr(settings, "browser_journal_max_entries", 500)),
                        clock=self._clock,
                    )
                except Exception as exc:
                    # Dispatch fails closed below if the operator enabled the
                    # journal but it could not be opened. Startup itself stays
                    # alive so the failure is visible in the recovery report.
                    self._journal_error = type(exc).__name__
        # Bounded in-memory feed of what the agent is doing (the dashboard's
        # live Activity view). Never persisted; entries are redacted/bounded.
        raw_activity_cap = getattr(settings, "browser_activity_max_events", 200)
        try:
            activity_cap = int(raw_activity_cap)
        except (TypeError, ValueError):
            activity_cap = 200
        self._activity: deque[dict[str, Any]] = deque(maxlen=max(20, min(activity_cap, 2000)))
        raw_excerpt_cap = getattr(settings, "browser_activity_excerpt_chars", _ACTIVITY_EXCERPT_LIMIT)
        try:
            excerpt_cap = int(raw_excerpt_cap)
        except (TypeError, ValueError):
            excerpt_cap = _ACTIVITY_EXCERPT_LIMIT
        self._activity_excerpt_limit = max(80, min(excerpt_cap, 2000))
        self._activity_seq = 0
        self._activity_lock = threading.Lock()

    def _record_activity(
        self,
        tenant: str,
        event: str,
        *,
        session_id: str = "",
        summary: str = "",
        url: str = "",
        excerpt: str = "",
        **fields: Any,
    ) -> None:
        """Append one bounded, redacted entry to the activity feed.

        Best-effort operator observability: a malformed field must never turn
        a browser operation into a failure, so this method cannot raise.
        """
        try:
            entry: dict[str, Any] = {
                "seq": 0,
                "ts": float(self._clock()),
                "event": _activity_text(event, 40),
                "tenant": _activity_text(tenant, 80),
                "session_id": _activity_text(session_id, 80),
                "url": redact_url(str(url or ""))[:_ACTIVITY_URL_LIMIT],
                "summary": _activity_text(summary),
            }
            if excerpt:
                entry["excerpt"] = _activity_text(excerpt, self._activity_excerpt_limit)
            for key, value in fields.items():
                if value is None or value == "":
                    continue
                if isinstance(value, bool | int | float):
                    entry[key] = value
                elif isinstance(value, list | tuple):
                    items = [_activity_text(item, 120) for item in list(value)[:10]]
                    if items:
                        entry[key] = items
                else:
                    entry[key] = _activity_text(value, 160)
            with self._activity_lock:
                self._activity_seq += 1
                entry["seq"] = self._activity_seq
                self._activity.append(entry)
        except Exception:
            # Activity is observability, never a gate on the actual operation.
            return

    def activity(self, tenant: str | None = None, *, since: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        """Copy of recent activity entries, optionally scoped and filtered.

        ``tenant=None`` is the operator view; the dashboard always passes the
        tenant derived from the authenticated key, so one tenant never sees
        another tenant's browsing.
        """
        with self._activity_lock:
            rows = [
                dict(entry)
                for entry in self._activity
                if int(entry.get("seq", 0)) > since and (tenant is None or entry.get("tenant") == tenant)
            ]
        if limit > 0:
            rows = rows[-limit:]
        return rows

    def activity_cursor(self) -> int:
        """Sequence number of the most recent activity entry (any tenant)."""
        with self._activity_lock:
            return self._activity_seq

    async def last_action(self, tenant: str, session_id: str, lease: str) -> dict[str, Any] | None:
        """Outcome of the last dispatched action on a session, if any.

        Bounded and never includes typed values. A resumed decision loop uses
        it as the first turn's ``last_result`` so the model can see the step
        an operator approved and executed before proposing the next one.
        """
        session = await self._resolve(tenant, session_id, lease)
        last = session.last_action
        return dict(last) if isinstance(last, dict) else None

    # -- internals ---------------------------------------------------------

    def _require_enabled(self) -> None:
        if not getattr(self.s, "browser_agent_enabled", False):
            raise BrowserDisabled(
                "interactive browsing is disabled; set WEBLENS_BROWSER_AGENT_ENABLED=true",
                code=None,
            )

    def _max_sessions(self) -> int:
        value = getattr(self.s, "browser_max_sessions_per_tenant", None)
        if value is None:
            value = getattr(self.s, "browser_max_sessions", 4)
        return int(value)

    def _idle_s(self) -> float:
        return float(getattr(self.s, "browser_session_idle_s", 600.0))

    def _max_steps(self) -> int:
        return int(getattr(self.s, "browser_max_steps", 40))

    def _max_actions(self) -> int:
        # Actions are bounded separately from navigations: a page can need many
        # clicks without many loads, and vice versa. Both are hard caps.
        return max(4, self._max_steps() * 4)

    def _max_typed(self) -> int:
        return int(getattr(self.s, "browser_max_typed_bytes", 4096))

    def _max_text(self) -> int:
        return int(getattr(self.s, "browser_max_text_chars", 8000))

    def _ttl(self) -> float:
        return float(getattr(self.s, "browser_action_ttl_s", 60.0))

    def _verify_timeout(self) -> float:
        return max(0.0, float(getattr(self.s, "browser_verify_timeout_s", 1.0)))

    def _handoff_enabled(self) -> bool:
        return bool(getattr(self.s, "browser_handoff_enabled", True))

    def _handoff_ttl(self) -> float:
        return float(getattr(self.s, "browser_handoff_ttl_s", 300.0))

    @staticmethod
    def _public_handoff(session: _Session) -> dict[str, Any] | None:
        handoff = session.handoff
        if not handoff:
            return None
        return {
            "handoff_id": handoff["handoff_id"],
            "reason": handoff["reason"],
            "started_at": handoff["started_at"],
            "expires_at": handoff["expires_at"],
            "visible": bool(handoff.get("visible")),
        }

    @staticmethod
    def _check_not_handed_off(session: _Session, what: str) -> None:
        handoff = session.handoff
        if not handoff:
            return
        reason = handoff.get("reason") or "manual takeover"
        raise BrowserActionRejected(
            f"manual takeover is in progress ({reason}); {what} is paused until browser_handoff_end",
            code=None,
        )

    async def _resolve(self, tenant: str, session_id: str, lease: str) -> _Session:
        """Fetch a live session, enforcing lease, closure and idle expiry.

        The lock is held only for the dictionary read; the idle-close path
        re-enters it after releasing, so a slow adapter call can never block
        every other tenant.
        """
        self._require_enabled()
        async with self._lock:
            session = self._sessions.get((tenant, session_id))
        if session is None or session.closed:
            raise BrowserSessionClosed(
                f"browser session {session_id!r} is not open for tenant {tenant!r}",
                code=None,
            )
        if not _token_matches(session.lease, lease):
            raise BrowserInvalidLease(
                "lease does not match this session; create a new session or reuse the lease returned with it",
                code=None,
            )
        idle_expired = False
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(
                    f"browser session {session_id!r} is not open for tenant {tenant!r}",
                    code=None,
                )
            now = self._clock()
            handoff = session.handoff
            if handoff and now > float(handoff.get("expires_at") or 0):
                # A forgotten takeover must not freeze the session forever. Timeout
                # is equivalent to an operator resuming: staged actions and tickets
                # are dead, and the epoch moves so nothing prepared before the human
                # touched the page can be replayed after it.
                session.handoff = None
                session.pending.clear()
                session.pending_approval = None
                session.epoch += 1
                handoff = None
            # Idle time while a human is mid-login must not close the page
            # underneath them; the handoff TTL is the only clock that applies.
            if handoff is None and now - session.last_used > self._idle_s():
                idle_expired = True
            else:
                session.last_used = now
        if idle_expired:
            await self._discard(session)
            raise BrowserSessionClosed(
                f"browser session {session_id!r} expired after {self._idle_s():.0f}s idle",
                code=None,
            )
        return session

    async def _discard(self, session: _Session) -> None:
        async with session.lock:
            if session.closed:
                return
            session.closed = True
            session.pending.clear()
            session.pending_approval = None
            session.handoff = None
        async with self._lock:
            self._sessions.pop((session.tenant, session.session_id), None)
        self._record_activity(
            session.tenant,
            "session_close",
            session_id=session.session_id,
            url=str(getattr(session.page, "url", "") or ""),
            summary="session closed",
            steps=session.steps,
            actions=session.actions,
        )
        try:
            await self.adapter.close_page(session.page)
        except Exception:
            pass

    def _annotate(self, observation: PageObservation) -> PageObservation:
        """Attach prompt-injection signals to an observation and redact secrets.

        The browser is a content-ingestion path like ``extract_url`` and
        ``crawl_site``, and every one of those scans what it returns. Doing it
        here - once, at the single point where a page becomes a value the agent
        reads - means a new adapter, a new tool, or a future background job
        cannot forget it and reopen the data/instruction boundary.

        Redaction happens here for the same reason. An observation reaches the
        model, the dashboard, the evidence list and the logs. A URL that
        carries a session token or a signed parameter is a credential that a
        page chose to put in the address bar, and it must not be carried
        onward just because the agent happened to observe it.

        This only *labels* the content. Nothing is stripped or rewritten: a
        caller must still see exactly what the page said, because silently
        editing retrieved text is its own correctness bug.
        """
        try:
            observation.injection = scan_injection(f"{observation.title}\n{observation.text}")
        except Exception:
            # The scanner is a warning signal, never a gate. A crash in it must
            # not take down observation of a legitimate page.
            observation.injection = ["scanner_error"]
        observation.url = redact_url(observation.url)
        # Copy each element before touching it: a fake adapter (and possibly a
        # real one) hands back the same dicts its page owns, so mutating in
        # place would rewrite the page state the next prepare depends on.
        redacted_elements: list[dict[str, Any]] = []
        for item in observation.elements:
            if not isinstance(item, dict):
                redacted_elements.append(item)
                continue
            copy = dict(item)
            href = copy.get("href")
            if isinstance(href, str) and href:
                copy["href"] = redact_url(href)
            if is_secret_element(copy):
                # The snapshot builder already redacts fields it recognises as
                # secret. Doing it again here - against the element's own
                # input type - means an adapter that skipped that step cannot
                # leak a password into an observation.
                copy["value"] = "REDACTED" if copy.get("value") else None
            redacted_elements.append(copy)
        observation.elements = redacted_elements
        return observation

    async def _snapshot(self, session: _Session) -> PageObservation | None:
        """Fresh adapter observation, or ``None`` when the page is unreadable.

        Used only to see what a prepared node actually is and whether the DOM
        moved under an approval. A failure here must never block a prepare:
        the conservative fallbacks (``sensitive``, ``allow_mutation``, an
        explicit predicate) still apply and a missing digest simply disables
        the extra drift comparison rather than rejecting everything.
        """
        try:
            return await self.adapter.observe(session.page, max_chars=self._max_text())
        except Exception:
            return None

    async def _engine_call(self, name: str, page: Any, *args: Any) -> Any:
        """Invoke an optional adapter capability (sync or async), else ``None``.

        Only the core read/act methods are part of the required adapter
        protocol; richer capabilities (html source, cookies, screenshot, pdf)
        are optional so a minimal adapter keeps working and the runtime reports
        "unsupported" instead of crashing.
        """
        fn = getattr(self.adapter, name, None)
        if not callable(fn):
            return None
        value = fn(page, *args)
        if inspect.isawaitable(value):
            value = await value
        return value

    def _adapter_capabilities(self) -> dict[str, Any]:
        caps_fn = getattr(self.adapter, "capabilities", None)
        if callable(caps_fn):
            try:
                caps = caps_fn()
            except Exception:
                caps = None
            if isinstance(caps, dict):
                return {str(key): value for key, value in caps.items()}
        return {"name": str(getattr(self.adapter, "name", "unknown"))}

    async def _purge_idle(self, tenant: str) -> None:
        now = self._clock()
        stale: list[_Session] = []
        async with self._lock:
            for (owner, _sid), session in list(self._sessions.items()):
                if owner != tenant or now - session.last_used <= self._idle_s():
                    continue
                # A human may be mid-login in the visible window; idle time
                # while the agent is paused must not close the page underneath
                # them. The takeover itself expires on its own TTL.
                if session.handoff and now <= float(session.handoff.get("expires_at") or 0):
                    continue
                stale.append(session)
        for session in stale:
            await self._discard(session)

    def _new_lease(self) -> str:
        return secrets.token_urlsafe(32)

    def _check_domain(self, session: _Session, url: str, *, redirected: bool = False) -> None:
        try:
            parts = urlsplit(url)
            scheme = parts.scheme
            netloc = parts.netloc
            hostname = parts.hostname or ""
        except ValueError as exc:
            # ``urlsplit`` raises on malformed bracket syntax ("A://[",
            # "http://[::1") and on a malformed port. This is a URL gate: a
            # hostile string must produce a typed rejection, not an uncaught
            # ValueError that the MCP layer rewraps into a text error.
            raise BrowserDomainBlocked(
                f"URL could not be parsed and is therefore refused: {exc}",
                code=None,
            ) from exc
        if scheme not in {"http", "https"}:
            where = "navigation landed on" if redirected else "only http(s) navigation is permitted, got"
            raise BrowserDomainBlocked(
                f"{where} a {scheme or 'schemeless'} URL; refusing it",
                code=None,
            )
        # Chromium normalises a backslash to a slash before parsing, so
        # ``https://evil.com\@example.com`` reaches evil.com while urlsplit
        # reports the host as example.com. A backslash in the authority is
        # therefore never a legitimate URL, and userinfo is refused outright:
        # it is a classic way to make a hostile host look like a trusted one.
        if "\\" in url:
            raise BrowserDomainBlocked(
                "backslashes are not permitted in a URL; the browser would rewrite them and change the host",
                code=None,
            )
        if "@" in (netloc or ""):
            raise BrowserDomainBlocked(
                "credentials-in-URL is not permitted; the visible host is not the requested host",
                code=None,
            )
        # The session allowlist is only half the boundary. An empty allowlist
        # means "any public host", not "any host": without this call the runtime
        # would happily navigate a session to 169.254.169.254 or 127.0.0.1 and
        # rely on the adapter to refuse, which no adapter is required to do.
        try:
            self._policy.check_url(url)
        except Exception as exc:
            raise BrowserDomainBlocked(
                f"destination refused by egress policy: {exc}",
                code=None,
            ) from exc
        if not _host_allowed(hostname, session.allowed_domains):
            allowed = ", ".join(session.allowed_domains) or "(none)"
            raise BrowserDomainBlocked(
                f"host {hostname!r} is outside this session's allowlist: {allowed}",
                code=None,
            )

    # -- public API --------------------------------------------------------

    async def create_session(
        self,
        tenant: str,
        allowed_domains: list[str] | None = None,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        """Open a background session. Returns the lease; store it, it is not
        recoverable from the session id."""
        self._require_enabled()
        await self._purge_idle(tenant)
        # Normalise once at the boundary: bare hosts, URL-form entries and
        # mixed case all reduce to the same hostname the adapter's route
        # handler already understands, so runtime and engine agree.
        domains: list[str] = []
        for raw_entry in allowed_domains or []:
            host = _entry_host(raw_entry)
            if host and host not in domains:
                domains.append(host)
        async with self._lock:
            live = [s for (owner, _), s in self._sessions.items() if owner == tenant and not s.closed]
            if len(live) >= self._max_sessions():
                raise BrowserBudgetExceeded(
                    f"tenant {tenant!r} already holds {len(live)} browser sessions "
                    f"(limit {self._max_sessions()}); close one first",
                    code=None,
                )
        page = await self.adapter.new_page(allowed_domains=domains)
        now = self._clock()
        session = _Session(
            session_id="bs_" + secrets.token_hex(12),
            tenant=tenant,
            lease=self._new_lease(),
            epoch=1,
            page=page,
            allowed_domains=domains,
            label=label,
            created_at=now,
            last_used=now,
        )
        overflow = False
        async with self._lock:
            # Recheck under the lock: concurrent creates awaited new_page at
            # the same time and must not both slip past the per-tenant cap.
            live = [s for (owner, _), s in self._sessions.items() if owner == tenant and not s.closed]
            if len(live) >= self._max_sessions():
                overflow = True
            else:
                self._sessions[(tenant, session.session_id)] = session
        if overflow:
            try:
                await self.adapter.close_page(page)
            except Exception:
                pass
            raise BrowserBudgetExceeded(
                f"tenant {tenant!r} already holds {len(live)} browser sessions "
                f"(limit {self._max_sessions()}); close one first",
                code=None,
            )
        self._record_activity(
            tenant,
            "session_open",
            session_id=session.session_id,
            summary=label or "session opened",
            allowed_domains=domains,
        )
        return {
            "session_id": session.session_id,
            "lease": session.lease,
            "epoch": session.epoch,
            "headless": True,
            "allowed_domains": list(domains),
            "label": label,
            "max_steps": self._max_steps(),
            "max_typed_bytes": self._max_typed(),
            "action_ttl_s": self._ttl(),
            "adapter": getattr(self.adapter, "name", "unknown"),
            "engine": getattr(self.adapter, "name", "unknown"),
            "capabilities": self._adapter_capabilities(),
        }

    async def list_sessions(self, tenant: str) -> list[dict[str, Any]]:
        self._require_enabled()
        await self._purge_idle(tenant)
        async with self._lock:
            live = [s for (owner, _), s in self._sessions.items() if owner == tenant and not s.closed]
        out: list[dict[str, Any]] = []
        for session in sorted(live, key=lambda s: s.created_at):
            url = getattr(session.page, "url", "")
            raw_title = getattr(session.page, "title", "")
            out.append(
                {
                    "session_id": session.session_id,
                    # The lease is deliberately omitted. It is the only
                    # credential that authorises operations on a session, and
                    # this listing is a read: a caller who can list sessions
                    # (an operator dashboard, a log scrape) must not thereby
                    # gain the power to drive them. It is returned once, by
                    # ``create_session``, to the caller that created it.
                    "has_lease": bool(session.lease),
                    "epoch": session.epoch,
                    # Same redaction rule as observations: a query parameter
                    # can carry a token the page put in the address bar.
                    "url": redact_url(url or ""),
                    "title": raw_title if isinstance(raw_title, str) else "",
                    "label": session.label,
                    "steps": session.steps,
                    "steps_remaining": max(0, self._max_steps() - session.steps),
                    "actions": session.actions,
                    "typed_bytes": session.typed_bytes,
                    "pending_approval": (session.pending_approval or {}).get("approval_id"),
                    "handoff": self._public_handoff(session),
                }
            )
        return out

    async def list_approvals(self, tenant: str) -> list[dict[str, Any]]:
        """Pending, unexpired approvals for a tenant.

        This is the approver's queue: it names what would run and the tickets
        needed to dispatch it, but never the lease, the sensitive value, or the
        typed payload. A listed approval is still unusable without the live
        session's lease and is rejected after expiry, navigation or DOM drift.
        """
        self._require_enabled()
        await self._purge_idle(tenant)
        now = self._clock()
        async with self._lock:
            live = [s for (owner, _), s in self._sessions.items() if owner == tenant and not s.closed]
        rows: list[dict[str, Any]] = []
        for session in sorted(live, key=lambda s: s.created_at):
            pending = session.pending_approval
            if not pending:
                continue
            prepared = session.pending.get(str(pending.get("action_hash") or ""))
            if prepared is None or not prepared.requires_approval:
                continue
            if prepared.expiry is not None and now > prepared.expiry:
                continue
            rows.append(
                {
                    "session_id": session.session_id,
                    "label": session.label,
                    "approval_id": prepared.approval_id,
                    "action_hash": prepared.action_hash,
                    "kind": prepared.kind.value,
                    "node": prepared.node,
                    "sensitive": prepared.sensitive,
                    "expiry": prepared.expiry,
                    "url": redact_url(str(getattr(session.page, "url", "") or "")),
                    "document_id": prepared.document_id,
                    "origin": prepared.origin,
                }
            )
        return rows

    def recovery_report(self, tenant: str | None = None) -> dict[str, Any]:
        """Uncertain effects and interrupted jobs from the task journal.

        A restart fences every live lease and invalidates every approval
        because neither is persisted. What remains is a list of effects that
        may or may not have reached a remote system. They are reported, never
        replayed automatically. Scope the report with ``tenant`` before showing
        it to a caller; an unscoped report is an operator view.
        """
        if self.journal is None:
            return {
                "journal_enabled": bool(self._journal_required),
                "journal_error": self._journal_error,
                "uncertain_effects": [],
                "interrupted_jobs": [],
                "counts": {"uncertain_effects": 0, "interrupted_jobs": 0},
            }
        report = self.journal.recovery_report(tenant=tenant)
        report["journal_error"] = self._journal_error
        return report

    def adblock_status(self) -> dict[str, Any]:
        """Aggregate network-filter evidence from the active browser adapter.

        Returns an empty mapping when the adapter has no filter (for example
        the recording fake used in tests) so the dashboard can render the
        activity feed without special-casing every backend.
        """
        metrics_fn = getattr(self.adapter, "adblock_metrics", None)
        if not callable(metrics_fn):
            return {}
        try:
            metrics: Any = cast(Any, metrics_fn)()
        except Exception:
            return {}
        if not isinstance(metrics, dict):
            return {}
        return {
            "enabled": bool(getattr(self.s, "browser_adblock_enabled", False)),
            "checked": int(metrics.get("checked", 0) or 0),
            "blocked": int(metrics.get("blocked", 0) or 0),
            "sources": dict(metrics.get("sources") or {}),
            "hosts": dict(list((metrics.get("blocked_hosts") or {}).items())[:10]),
        }

    async def handoff_state(self, tenant: str, session_id: str, lease: str) -> dict[str, Any] | None:
        """Return the active manual takeover for this session, or ``None``."""
        session = await self._resolve(tenant, session_id, lease)
        return self._public_handoff(session)

    async def begin_handoff(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Pause the agent and hand the page to a human operator.

        The operator presents the same session lease as the agent: a takeover
        is not a way for an unrelated caller to seize a session. While active,
        agent navigation, preparation and dispatch are refused; observation
        stays available so the agent can see the page when it resumes.
        """
        if not self._handoff_enabled():
            raise BrowserActionRejected(
                "manual takeover is disabled; set WEBLENS_BROWSER_HANDOFF_ENABLED=true",
                code=None,
            )
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.handoff:
                raise BrowserActionRejected(
                    "manual takeover is already in progress for this session",
                    code=None,
                )
            now = self._clock()
            expires_at = now + self._handoff_ttl()
            visible = False
            reveal = getattr(self.adapter, "reveal", None)
            if callable(reveal):
                try:
                    reveal_fn = cast(Any, reveal)
                    visible = bool(await reveal_fn(session.page))
                except Exception:
                    visible = False
            # A prepared action, or an approval ticket issued for one, was
            # consented against a page the human is about to change. Granting
            # the takeover clears both and advances the epoch, so nothing from
            # the agent's turn can be replayed after it.
            session.pending.clear()
            session.pending_approval = None
            session.epoch += 1
            session.handoff = {
                "handoff_id": "bh_" + secrets.token_hex(10),
                "reason": str(reason or "")[:200],
                "started_at": now,
                "expires_at": expires_at,
                "visible": visible,
            }
            session.last_used = now
            observation = self._annotate(await self.adapter.observe(session.page, max_chars=self._max_text()))
            self._record_activity(
                tenant,
                "handoff",
                session_id=session.session_id,
                url=str(observation.url or ""),
                summary=str(session.handoff["reason"] or "manual takeover"),
                visible=bool(visible),
                challenge=bool(observation.challenge),
                challenge_vendor=str(getattr(observation, "challenge_vendor", "") or ""),
                excerpt=str(observation.text or ""),
            )
            return {
                "status": "handoff_active",
                "session_id": session.session_id,
                "handoff_id": session.handoff["handoff_id"],
                "reason": session.handoff["reason"],
                "started_at": session.handoff["started_at"],
                "expires_at": session.handoff["expires_at"],
                "visible": visible,
                "note": (
                    "browser window revealed for manual takeover"
                    if visible
                    else "no window was revealed (headless browser); set WEBLENS_BROWSER_VISIBLE=true "
                    "to show the session window, or watch through the dashboard"
                ),
                "observation": observation.to_dict(),
            }

    async def end_handoff(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        handoff_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume the agent after a manual takeover with a fresh observation."""
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            handoff = session.handoff
            if not handoff:
                raise BrowserActionRejected(
                    "no manual takeover is active for this session",
                    code=None,
                )
            if handoff_id and not _token_matches(str(handoff.get("handoff_id", "")), handoff_id):
                raise BrowserActionRejected(
                    "handoff_id does not match the active manual takeover",
                    code=None,
                )
            observation = await self.adapter.observe(session.page, max_chars=self._max_text())
            final_url = str(getattr(observation, "url", "") or "")
            if final_url and final_url != "about:blank":
                try:
                    self._check_domain(session, final_url)
                except BrowserDomainBlocked:
                    # Keep the takeover active so the operator can navigate the
                    # window back inside the allowlist and resume cleanly.
                    raise BrowserDomainBlocked(
                        "the manual takeover left this session's allowed domains; navigate the "
                        "browser back inside the allowlist before resuming the agent",
                        code=None,
                    ) from None
            session.handoff = None
            session.pending.clear()
            session.pending_approval = None
            session.epoch += 1
            session.last_used = self._clock()
            observation = self._annotate(observation)
            self._record_activity(
                tenant,
                "resumed",
                session_id=session.session_id,
                url=str(observation.url or ""),
                summary="agent resumed after manual takeover",
                epoch=session.epoch,
                challenge=bool(observation.challenge),
            )
            return {
                "status": "resumed",
                "session_id": session.session_id,
                "handoff_id": handoff.get("handoff_id"),
                "epoch": session.epoch,
                "observation": observation.to_dict(),
            }

    async def navigate(self, tenant: str, session_id: str, lease: str, url: str) -> PageObservation:
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(
                    f"browser session {session_id!r} is no longer open",
                    code=None,
                )
            self._check_not_handed_off(session, "agent navigation")
            self._check_domain(session, url)
            if session.steps >= self._max_steps():
                raise BrowserBudgetExceeded(
                    f"navigation budget exhausted ({self._max_steps()} steps); close the session or raise "
                    "WEBLENS_BROWSER_MAX_STEPS",
                    code=None,
                )
            session.steps += 1
            # Prepared actions are deliberately *not* cleared here. The
            # generation check in execute_action turns them into
            # BrowserStaleElement, which tells the caller to observe and
            # re-prepare; silently forgetting them would surface as a generic
            # rejection instead.
            try:
                await self.adapter.navigate(session.page, url)
            except Exception as exc:
                self._record_activity(
                    tenant,
                    "error",
                    session_id=session.session_id,
                    url=url,
                    summary=f"navigate failed: {type(exc).__name__}",
                )
                raise
            session.epoch += 1
            session.last_used = self._clock()
            observation = await self.adapter.observe(session.page, max_chars=self._max_text())
            # The engine checks where it landed, but the runtime must not depend
            # on the adapter doing so: an adapter that follows a redirect, or a
            # future adapter, or a compromised one must not be the only thing
            # between this session's allowlist and the open internet. Verify the
            # document actually reached before returning it to the caller.
            final_url = str(getattr(observation, "url", "") or "")
            if final_url and final_url != url:
                try:
                    self._check_domain(session, final_url, redirected=True)
                except BrowserDomainBlocked:
                    # A refused landing is not a navigation this session took:
                    # nothing was read from the offending document, so it must
                    # not count against the caller's step budget.
                    session.steps -= 1
                    session.epoch -= 1
                    self._record_activity(
                        tenant,
                        "blocked",
                        session_id=session.session_id,
                        url=final_url,
                        summary="redirect left the session allowlist",
                    )
                    raise
            annotated = self._annotate(observation)
            self._record_activity(
                tenant,
                "challenge" if annotated.challenge else "navigate",
                session_id=session.session_id,
                url=str(annotated.url or ""),
                summary=str(annotated.title or "") or str(annotated.url or "(untitled)"),
                title=annotated.title,
                steps=session.steps,
                chars=len(annotated.text or ""),
                paragraphs=_paragraph_count(annotated.text),
                challenge=bool(annotated.challenge),
                challenge_vendor=str(getattr(annotated, "challenge_vendor", "") or ""),
                excerpt=str(annotated.text or ""),
            )
            return annotated

    def _verify_landing(self, session: _Session, observation: PageObservation) -> None:
        """Refuse content read from a document that left the allowlist.

        A click, submit, redirect or dialog can move the page without going
        through ``navigate``; the runtime cannot rely on the adapter alone to
        enforce the session boundary. A manual takeover is exempt because the
        human may be logging in elsewhere; resuming re-checks the page.
        """
        if session.handoff is not None:
            return
        final_url = str(getattr(observation, "url", "") or "")
        if not final_url or final_url == "about:blank":
            return
        self._check_domain(session, final_url, redirected=True)

    async def observe(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        record: bool = True,
        offset: int = 0,
        limit: int | None = None,
    ) -> PageObservation:
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise BrowserActionRejected("offset must be an integer >= 0", code=None)
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 30000)):
            raise BrowserActionRejected("limit must be an integer in 1..30000", code=None)
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(
                    f"browser session {session_id!r} is no longer open",
                    code=None,
                )
            session.last_used = self._clock()
            if limit is not None:
                # Fetch one extra character so the caller can tell "exactly
                # this much text exists" from "there is more to page through".
                fetch_chars = min(30000, offset + limit + 1)
            elif offset:
                fetch_chars = min(30000, offset + self._max_text() + 1)
            else:
                fetch_chars = self._max_text()
            observation = await self.adapter.observe(session.page, max_chars=fetch_chars)
            self._verify_landing(session, observation)
            annotated = self._annotate(observation)
            if offset or limit is not None:
                full_text = annotated.text or ""
                end = offset + limit if limit is not None else None
                sliced = full_text[offset:end]
                annotated.text = sliced
                annotated.text_offset = offset
                # Text fetched from the adapter is itself capped at 30000
                # characters; if we are still sitting on that cap there may be
                # more on the page even when the requested window is filled.
                more_in_fetched = offset + len(sliced) < len(full_text)
                at_fetch_cap = len(full_text) >= 30000 and (end is None or end >= len(full_text))
                annotated.text_truncated = bool(limit is not None and (more_in_fetched or at_fetch_cap))
                annotated.next_offset = offset + len(sliced) if annotated.text_truncated else None
            if record:
                self._record_activity(
                    tenant,
                    "challenge" if annotated.challenge else "read",
                    session_id=session.session_id,
                    url=str(annotated.url or ""),
                    summary=(
                        f"read {len(annotated.text or '')} chars from "
                        f"{annotated.title or annotated.url or '(untitled)'}"
                    ),
                    title=annotated.title,
                    chars=len(annotated.text or ""),
                    paragraphs=_paragraph_count(annotated.text),
                    challenge=bool(annotated.challenge),
                    challenge_vendor=str(getattr(annotated, "challenge_vendor", "") or ""),
                    excerpt=str(annotated.text or ""),
                )
            return annotated

    async def find(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        query: str,
        *,
        limit: int = 10,
        record: bool = True,
    ) -> dict[str, Any]:
        """Search the current observation for text and matching elements.

        A discovery helper for small models: instead of re-reading the whole
        page they can ask "where does X appear?" and get bounded snippets plus
        the actionable refs whose name/value/href matched.
        """
        needle = str(query or "").strip()
        if not needle:
            raise BrowserActionRejected("query must be a non-empty string", code=None)
        if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 50):
            raise BrowserActionRejected("limit must be an integer in 1..50", code=None)
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(f"browser session {session_id!r} is no longer open", code=None)
            session.last_used = self._clock()
            observation = await self.adapter.observe(session.page, max_chars=self._max_text())
            self._verify_landing(session, observation)
            annotated = self._annotate(observation)
            text = annotated.text or ""
            lowered = text.lower()
            needle_lower = needle.lower()
            matches: list[dict[str, Any]] = []
            start = 0
            while len(matches) < limit:
                found = lowered.find(needle_lower, start)
                if found < 0:
                    break
                begin = max(0, found - 80)
                end = min(len(text), found + len(needle) + 80)
                matches.append(
                    {
                        "offset": found,
                        "snippet": ("..." if begin > 0 else "") + text[begin:end] + ("..." if end < len(text) else ""),
                    }
                )
                start = found + max(1, len(needle))
            elements: list[dict[str, Any]] = []
            for item in annotated.elements:
                haystack = " ".join(
                    str(item.get(key) or "") for key in ("name", "value", "href", "placeholder", "role")
                ).lower()
                if needle_lower in haystack:
                    elements.append(
                        {
                            "ref": item.get("ref"),
                            "role": item.get("role"),
                            "name": item.get("name"),
                            "href": item.get("href"),
                        }
                    )
                if len(elements) >= limit:
                    break
            if record:
                self._record_activity(
                    tenant,
                    "find",
                    session_id=session.session_id,
                    url=str(annotated.url or ""),
                    summary=f"find {needle!r}: {len(matches)} text, {len(elements)} elements",
                    challenge=bool(annotated.challenge),
                )
            return {
                "status": "blocked" if annotated.challenge else "ok",
                "query": needle,
                "url": annotated.url,
                "challenge_vendor": annotated.challenge_vendor,
                "text_matches": matches,
                "elements": elements,
                "count": len(matches) + len(elements),
            }

    async def wait_for(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        text_contains: str | None = None,
        url_contains: str | None = None,
        selector_present: str | None = None,
        timeout_s: float | None = None,
        poll_s: float = 0.15,
    ) -> dict[str, Any]:
        """Poll the current page until a predicate matches or the timeout ends.

        Bounded by ``timeout_s`` (capped at 30 s); an absent predicate is a bad
        request, not an immediate success. The page is not charged a step.
        """
        predicate = VerificationPredicate(
            text_contains=text_contains,
            url_contains=url_contains,
            selector_present=selector_present,
        )
        if predicate.is_empty():
            raise BrowserActionRejected(
                "wait_for needs at least one of text_contains, url_contains or selector_present",
                code=None,
            )
        wait_s = 5.0 if timeout_s is None else float(timeout_s)
        if not (0.0 <= wait_s <= 30.0):
            raise BrowserActionRejected("timeout_s must be between 0 and 30", code=None)
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(f"browser session {session_id!r} is no longer open", code=None)
            session.last_used = self._clock()
            started = time.monotonic()
            deadline = started + wait_s
            observation = await self.adapter.observe(session.page, max_chars=self._max_text())
            while True:
                self._verify_landing(session, observation)
                annotated = self._annotate(observation)
                if annotated.challenge:
                    self._record_activity(
                        tenant,
                        "challenge",
                        session_id=session.session_id,
                        url=str(annotated.url or ""),
                        summary="challenge detected while waiting",
                        challenge=True,
                        challenge_vendor=str(getattr(annotated, "challenge_vendor", "") or ""),
                    )
                    return {
                        "status": "blocked",
                        "matched": False,
                        "challenge_vendor": annotated.challenge_vendor,
                        "elapsed_s": round(time.monotonic() - started, 3),
                        "observation": annotated.to_dict(),
                    }
                matched, summary = self._verify(predicate, annotated)
                if matched or time.monotonic() >= deadline:
                    elapsed = round(time.monotonic() - started, 3)
                    if matched:
                        self._record_activity(
                            tenant,
                            "wait",
                            session_id=session.session_id,
                            url=str(annotated.url or ""),
                            summary=f"wait matched: {summary}",
                        )
                    return {
                        "status": "ok" if matched else "timeout",
                        "matched": bool(matched),
                        "detail": summary,
                        "elapsed_s": elapsed,
                        "observation": annotated.to_dict(),
                    }
                await asyncio.sleep(max(0.01, min(poll_s, max(0.0, deadline - time.monotonic()))))
                observation = await self.adapter.observe(session.page, max_chars=self._max_text())

    async def extract(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        """Apply a declarative extraction schema to the live document.

        Read-only and allowlist-checked: the same landing and challenge checks
        as ``observe`` run first. A bot wall returns ``blocked`` and does not run
        the schema; a malformed schema is rejected before touching the page.
        """
        try:
            parse_schema(schema)
            summary = schema_summary(schema)
        except ExtractionSchemaError as exc:
            raise BrowserActionRejected(f"invalid extraction schema: {exc}", code=None) from exc
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(f"browser session {session_id!r} is no longer open", code=None)
            session.last_used = self._clock()
            observation = await self._inspect_document(session)
            self._verify_landing(session, observation)
            annotated = self._annotate(observation)
            if annotated.challenge:
                self._record_activity(
                    tenant,
                    "challenge",
                    session_id=session.session_id,
                    url=str(annotated.url or ""),
                    summary="challenge detected before extraction",
                    challenge=True,
                    challenge_vendor=str(getattr(annotated, "challenge_vendor", "") or ""),
                )
                return {
                    "status": "blocked",
                    "challenge_vendor": annotated.challenge_vendor,
                    "url": annotated.url,
                    "records": [],
                }
            result = await self.adapter.extract(
                session.page,
                schema,
                base_url=str(getattr(session.page, "url", "") or ""),
            )
            self._record_activity(
                tenant,
                "extract",
                session_id=session.session_id,
                url=str(annotated.url or ""),
                summary=f"extract {summary} -> {result.get('count', 0)} record(s)",
            )
            return {
                **result,
                "url": annotated.url,
                "title": annotated.title,
                "challenge": False,
            }

    async def act(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        kind: ActionKind | str,
        *,
        node: str = "",
        value: str = "",
        sensitive: bool = False,
        verification: VerificationPredicate | None = None,
        allow_mutation: bool = False,
    ) -> dict[str, Any]:
        """One-call convenience over prepare + execute.

        Read-only actions execute immediately and return their verified result.
        Anything sensitive, consequential or carrying a predicate that needs
        approval returns the same approval ticket as ``prepare_action`` and is
        *not* dispatched. This collapses the common model loop from five calls
        to one (or two for a gated action into approval + execute).
        """
        prepared = await self.prepare_action(
            tenant,
            session_id,
            lease,
            kind,
            node=node,
            value=value,
            sensitive=sensitive,
            verification=verification,
            allow_mutation=allow_mutation,
        )
        if prepared.status != "prepared":
            return {
                "status": "waiting_approval",
                "mode": "approval_required",
                "prepared": prepared.to_dict(),
                "hint": "ask the operator to approve, then call browser_action_execute with this action_hash",
            }
        result = await self.execute_action(tenant, session_id, lease, None, prepared.action_hash)
        return {
            "status": result.semantic_status,
            "mode": "executed",
            "prepared": prepared.to_dict(),
            "result": result.to_dict(),
        }

    async def screenshot(self, tenant: str, session_id: str, lease: str) -> bytes | None:
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(
                    f"browser session {session_id!r} is no longer open",
                    code=None,
                )
            self._check_not_handed_off(session, "taking screenshots")
            session.last_used = self._clock()
            # A screenshot is pixels of whatever is on screen, so it can carry
            # a password or token that observation redaction deliberately
            # strips. Refuse it on any document that contains a secret field,
            # and fail closed when the page cannot be inspected at all.
            snap = await self._snapshot(session)
            if snap is None:
                raise BrowserActionRejected(
                    "screenshots are not available because the page could not be inspected for secret fields",
                    code=None,
                )
            if any(is_secret_element(el) for el in snap.elements):
                raise BrowserActionRejected(
                    "screenshots are not available for pages containing secret fields",
                    code=None,
                )
            now = self._clock()
            if any(
                prepared.sensitive and (prepared.expiry is None or now <= prepared.expiry)
                for prepared in session.pending.values()
            ):
                raise BrowserActionRejected(
                    "screenshots are not available while a sensitive action is pending approval",
                    code=None,
                )
            shot = getattr(self.adapter, "screenshot", None)
            if shot is None:
                return None
            image = await shot(session.page)
            if image is not None:
                self._record_activity(
                    tenant,
                    "screenshot",
                    session_id=session.session_id,
                    url=str(getattr(session.page, "url", "") or ""),
                    summary="screenshot captured",
                    bytes=len(image),
                )
            return image

    async def pdf(self, tenant: str, session_id: str, lease: str) -> bytes | None:
        """PDF render of the current document, under the screenshot guardrails."""
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(f"browser session {session_id!r} is no longer open", code=None)
            self._check_not_handed_off(session, "rendering PDFs")
            session.last_used = self._clock()
            snap = await self._snapshot(session)
            if snap is None:
                raise BrowserActionRejected(
                    "PDF export is not available because the page could not be inspected for secret fields",
                    code=None,
                )
            if any(is_secret_element(el) for el in snap.elements):
                raise BrowserActionRejected(
                    "PDF export is not available for pages containing secret fields", code=None
                )
            now = self._clock()
            if any(
                prepared.sensitive and (prepared.expiry is None or now <= prepared.expiry)
                for prepared in session.pending.values()
            ):
                raise BrowserActionRejected(
                    "PDF export is not available while a sensitive action is pending approval",
                    code=None,
                )
            maker = getattr(self.adapter, "pdf", None)
            if maker is None:
                return None
            data = await maker(session.page)
            if data is not None:
                self._record_activity(
                    tenant,
                    "pdf",
                    session_id=session.session_id,
                    url=str(getattr(session.page, "url", "") or ""),
                    summary="pdf rendered",
                    bytes=len(data),
                )
            return data

    async def _inspect_document(self, session: _Session) -> PageObservation:
        """Observation for paths that only need URL, title and challenge state.

        Adapters that implement ``observe_document`` skip the readability text
        and element snapshot (both unused by document views and extraction);
        anything else falls back to a full ``observe``. Challenge verdicts are
        identical: the probe defers to ``observe`` on any candidate marker.
        """
        probe = cast(
            "Callable[..., Any] | None",
            getattr(self.adapter, "observe_document", None),
        )
        if callable(probe):
            return await probe(session.page, max_chars=self._max_text())
        return await self.adapter.observe(session.page, max_chars=self._max_text())

    async def _read_document(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        max_chars: int,
        summary: str,
        record: bool = True,
        read_limit: int | None = None,
    ) -> tuple[_Session, str, PageObservation, dict[str, Any]]:
        """Resolve a session and return (session, html, observation, info).

        Shared by the read-only document views (html, links, metadata, tables,
        forms, tree, structured data, markdown). Every one of them gets the same
        landing and challenge checks as ``observe``: a bot wall yields ``blocked``
        and never hands back its HTML as if it were the page the caller asked
        for. ``read_limit`` raises the HTML input bound (up to 2M chars) for
        derived views while keeping the public ``max_chars`` validation.
        """
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not (200 <= max_chars <= 200_000):
            raise BrowserActionRejected("max_chars must be an integer in 200..200000", code=None)
        limit_chars = read_limit if read_limit is not None else max_chars
        if not isinstance(limit_chars, int) or isinstance(limit_chars, bool) or not (200 <= limit_chars <= 2_000_000):
            raise BrowserActionRejected("read_limit must be an integer in 200..2000000", code=None)
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(f"browser session {session_id!r} is no longer open", code=None)
            session.last_used = self._clock()
            observation = await self._inspect_document(session)
            self._verify_landing(session, observation)
            annotated = self._annotate(observation)
            if annotated.challenge:
                self._record_activity(
                    tenant,
                    "challenge",
                    session_id=session.session_id,
                    url=str(annotated.url or ""),
                    summary=f"challenge detected before {summary}",
                    challenge=True,
                    challenge_vendor=str(getattr(annotated, "challenge_vendor", "") or ""),
                )
                return (
                    session,
                    "",
                    annotated,
                    {
                        "status": "blocked",
                        "challenge_vendor": annotated.challenge_vendor,
                        "url": annotated.url,
                        "title": annotated.title,
                    },
                )
            html = await self._page_html(session)
            if record:
                self._record_activity(
                    tenant,
                    summary,
                    session_id=session.session_id,
                    url=str(annotated.url or ""),
                    summary=f"{summary} {len(html)} chars from {annotated.title or annotated.url or '(untitled)'}",
                    chars=len(html),
                )
            if len(html) > limit_chars:
                info = {
                    "status": "ok",
                    "url": annotated.url,
                    "title": annotated.title,
                    "truncated": True,
                    "chars": limit_chars,
                    "total_chars": len(html),
                }
                html = html[:limit_chars]
            else:
                info = {
                    "status": "ok",
                    "url": annotated.url,
                    "title": annotated.title,
                    "truncated": False,
                    "chars": len(html),
                    "total_chars": len(html),
                }
            return session, html, annotated, info

    async def _page_html(self, session: _Session) -> str:
        raw = await self._engine_call("content", session.page)
        if isinstance(raw, str) and raw:
            return strip_cosmetic_styles(raw)
        fallback = getattr(session.page, "html", "")
        return strip_cosmetic_styles(fallback) if isinstance(fallback, str) else ""

    async def html(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        max_chars: int = 20000,
        selector: str | None = None,
    ) -> dict[str, Any]:
        """Sanitised HTML source of the live document (bounded, challenge-checked)."""
        scoped_selector = str(selector).strip() if selector is not None else ""
        _session, html, _annotated, info = await self._read_document(
            tenant,
            session_id,
            lease,
            max_chars=max_chars,
            summary="html",
            read_limit=200_000 if scoped_selector else None,
        )
        if info.get("status") == "blocked":
            return {**info, "html": ""}
        if scoped_selector:
            try:
                scoped = select_html(html, scoped_selector, max_chars=max_chars)
            except ValueError as exc:
                raise BrowserActionRejected(str(exc), code=None) from exc
            warnings: list[str] = list(scoped.get("warnings") or ())
            source_truncated = bool(info.get("truncated"))
            if source_truncated:
                warnings.append("source_truncated")
            return {
                "status": "ok",
                "url": info.get("url", ""),
                "title": info.get("title", ""),
                "html": scoped["html"],
                "chars": scoped["chars"],
                "total_chars": scoped["total_chars"],
                "truncated": bool(scoped["truncated"] or source_truncated),
                "selector": scoped_selector,
                "source_chars": info.get("chars", 0),
                "source_total_chars": info.get("total_chars", 0),
                "source_truncated": source_truncated,
                "warnings": warnings,
            }
        return {**info, "html": html}

    async def links(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        limit: int = 100,
        max_chars: int = 200_000,
        selector: str | None = None,
    ) -> dict[str, Any]:
        """Outbound/inbound http(s) links in document order."""
        _session, html, annotated, info = await self._read_document(
            tenant, session_id, lease, max_chars=max_chars, summary="links"
        )
        if info.get("status") == "blocked":
            return {**info, "links": [], "count": 0, "truncated": False, "selector": selector or ""}
        try:
            result = extract_links(html, str(annotated.url or ""), limit=limit, selector=selector)
        except ValueError as exc:
            raise BrowserActionRejected(str(exc), code=None) from exc
        return {**info, **result}

    async def metadata(self, tenant: str, session_id: str, lease: str) -> dict[str, Any]:
        """Title, description, canonical URL, social tags, headings and counts."""
        _session, html, annotated, info = await self._read_document(
            tenant, session_id, lease, max_chars=200_000, summary="metadata"
        )
        if info.get("status") == "blocked":
            return {**info, "headings": [], "og": {}, "twitter": {}, "counts": {}}
        result = extract_metadata(html, str(annotated.url or ""))
        return {**info, **result}

    async def tables(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        max_tables: int = 20,
        max_rows: int = 200,
        selector: str | None = None,
        format: str = "json",
    ) -> dict[str, Any]:
        """HTML tables as headers and rows of text cells, bounded."""
        fmt = str(format or "json").strip().lower()
        if fmt not in {"json", "csv"}:
            raise BrowserActionRejected("format must be 'json' or 'csv'", code=None)
        _session, html, annotated, info = await self._read_document(
            tenant, session_id, lease, max_chars=200_000, summary="tables"
        )
        if info.get("status") == "blocked":
            return {**info, "tables": [], "count": 0, "truncated": False, "selector": selector or ""}
        cap_tables = max(1, min(int(max_tables or 20), 50))
        cap_rows = max(1, min(int(max_rows or 200), 1000))
        try:
            result = extract_tables(html, max_tables=cap_tables, max_rows=cap_rows, selector=selector)
        except ValueError as exc:
            raise BrowserActionRejected(str(exc), code=None) from exc
        payload: dict[str, Any] = {**info, **result, "format": fmt}
        if fmt == "csv":
            csv_text, csv_truncated = tables_to_csv(result["tables"])
            payload["csv"] = csv_text
            payload["csv_truncated"] = csv_truncated
        return payload

    async def markdown(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        *,
        selector: str | None = None,
        main_only: bool = False,
        links: bool = True,
        images: bool = True,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        """Render the live document (or a CSS subtree) as bounded Markdown."""
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not (100 <= max_chars <= 200_000):
            raise BrowserActionRejected("max_chars must be an integer in 100..200000", code=None)
        _session, html, annotated, info = await self._read_document(
            tenant,
            session_id,
            lease,
            max_chars=20000,
            read_limit=2_000_000,
            summary="markdown",
        )
        if info.get("status") == "blocked":
            return {**info, "markdown": "", "chars": 0}
        try:
            result = html_to_markdown(
                html,
                str(annotated.url or ""),
                selector=selector,
                main_only=main_only,
                links=links,
                images=images,
                max_chars=max_chars,
            )
        except MarkdownError as exc:
            raise BrowserActionRejected(str(exc), code=None) from exc
        source_truncated = bool(info.get("truncated"))
        warnings: list[str] = list(result.get("warnings") or ())
        if source_truncated:
            warnings.append("source_truncated")
        return {
            "status": "ok",
            "url": annotated.url,
            "title": annotated.title,
            **result,
            "warnings": warnings,
            "source_chars": info.get("chars", 0),
            "source_total_chars": info.get("total_chars", 0),
            "source_truncated": source_truncated,
        }

    async def forms(self, tenant: str, session_id: str, lease: str) -> dict[str, Any]:
        """Form structure: action, method, field names/types/options; never values."""
        _session, html, annotated, info = await self._read_document(
            tenant, session_id, lease, max_chars=200_000, summary="forms"
        )
        if info.get("status") == "blocked":
            return {**info, "forms": [], "count": 0, "truncated": False}
        result = extract_forms(html, str(annotated.url or ""))
        return {**info, **result}

    async def tree(self, tenant: str, session_id: str, lease: str, *, max_chars: int = 6000) -> dict[str, Any]:
        """Document outline: heading hierarchy, landmarks, structural counts."""
        _session, html, annotated, info = await self._read_document(
            tenant, session_id, lease, max_chars=200_000, summary="tree"
        )
        if info.get("status") == "blocked":
            return {**info, "outline": [], "headings": [], "landmarks": [], "counts": {}}
        result = page_tree(html, str(annotated.url or ""), max_chars=max_chars)
        return {**info, **result}

    async def structured_data(self, tenant: str, session_id: str, lease: str) -> dict[str, Any]:
        """JSON-LD blocks embedded in the document, parsed and bounded."""
        _session, html, annotated, info = await self._read_document(
            tenant, session_id, lease, max_chars=200_000, summary="structured_data"
        )
        if info.get("status") == "blocked":
            return {**info, "items": [], "count": 0, "invalid": 0, "truncated": False}
        result = extract_jsonld(html)
        return {**info, **result}

    async def cookies(self, tenant: str, session_id: str, lease: str) -> dict[str, Any]:
        """Cookie names/domains/flags for this session; values are redacted."""
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(f"browser session {session_id!r} is no longer open", code=None)
            self._check_not_handed_off(session, "reading cookies")
            session.last_used = self._clock()
            raw = await self._engine_call("cookies", session.page)
            items: list[dict[str, Any]] = []
            for cookie in raw if isinstance(raw, list) else []:
                if not isinstance(cookie, dict):
                    continue
                items.append(
                    {
                        "name": str(cookie.get("name") or "")[:200],
                        "domain": str(cookie.get("domain") or "")[:200],
                        "path": str(cookie.get("path") or "")[:200],
                        "httpOnly": bool(cookie.get("httpOnly", cookie.get("httponly", False))),
                        "secure": bool(cookie.get("secure", False)),
                        "sameSite": str(cookie.get("sameSite", "") or "")[:20],
                        "expires": cookie.get("expires"),
                        "value": REDACTED,
                    }
                )
                if len(items) >= 500:
                    break
            self._record_activity(
                tenant,
                "cookies",
                session_id=session.session_id,
                url=str(getattr(session.page, "url", "") or ""),
                summary=f"cookies listed: {len(items)}",
            )
            return {
                "status": "ok",
                "url": redact_url(str(getattr(session.page, "url", "") or "")),
                "cookies": items,
                "count": len(items),
                "values_redacted": True,
            }

    async def prepare_action(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        kind: ActionKind | str,
        *,
        node: str = "",
        value: str = "",
        sensitive: bool = False,
        verification: VerificationPredicate | None = None,
        allow_mutation: bool = False,
    ) -> PreparedAction:
        """Stage an action. Nothing touches the page here.

        A mutating or sensitive action comes back ``waiting_approval`` with an
        ``approval_id`` and an ``expiry``; read-only actions come back
        ``prepared`` and can be executed with the hash alone.
        """
        session = await self._resolve(tenant, session_id, lease)
        try:
            action = ActionKind(str(kind))
        except ValueError as exc:
            raise BrowserActionRejected(
                f"unsupported action {kind!r}; allowed: {', '.join(k.value for k in ActionKind)}",
                code=None,
            ) from exc

        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(
                    f"browser session {session_id!r} is no longer open",
                    code=None,
                )
            self._check_not_handed_off(session, "staging actions")
            now = self._clock()
            # Opportunistically drop expired staged actions so the pending map
            # cannot grow without bound and stale sensitive values are not
            # retained past their approval TTL.
            for stale_hash, stale in list(session.pending.items()):
                stale_expiry = stale.expiry if stale.expiry is not None else stale.created_at + self._ttl()
                if now > stale_expiry:
                    session.pending.pop(stale_hash, None)
                    if (session.pending_approval or {}).get("action_hash") == stale_hash:
                        session.pending_approval = None
            pending_cap = max(self._max_actions() * 4, 16)
            if len(session.pending) >= pending_cap:
                raise BrowserBudgetExceeded(
                    f"too many staged actions are pending ({pending_cap}); "
                    "execute them or let them expire before preparing more",
                    code=None,
                )
            if action is ActionKind.NAVIGATE:
                raise BrowserActionRejected(
                    "use browser_navigate for navigation; it carries the step budget",
                    code=None,
                )
            if action is ActionKind.CLOSE:
                raise BrowserActionRejected(
                    "use browser_session_close to end a session",
                    code=None,
                )
            if action is ActionKind.EVALUATE:
                # Page-context JavaScript is the most powerful action in the
                # vocabulary: opt-in at the deployment level, bounded in size,
                # and still always approval-gated below so a person reads the
                # exact expression before it runs.
                if not bool(getattr(self.s, "browser_evaluate_enabled", False)):
                    raise BrowserActionRejected(
                        "JavaScript evaluation is disabled; set WEBLENS_BROWSER_EVALUATE_ENABLED=true "
                        "to opt in (approval is still required for every call)",
                        code=None,
                    )
                if not str(value or "").strip():
                    raise BrowserActionRejected("evaluate requires a JavaScript expression in value", code=None)
                if len(value) > 4000:
                    raise BrowserActionRejected("evaluate expression must be at most 4000 characters", code=None)
            # Reject unencodable text before it reaches a digest or adapter. A
            # lone surrogate would otherwise escape as a raw UnicodeEncodeError
            # instead of the typed rejection callers know how to handle.
            for field_name, field_value in (("node", node), ("value", value)):
                try:
                    str(field_value).encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise BrowserActionRejected(
                        f"{field_name} must be valid UTF-8 text",
                        code=None,
                    ) from exc

            warnings: list[str] = []
            # Resolve refs against the live document before deciding whether the
            # action is consequential. Judging the literal string "e3" would
            # let a "Buy now" button through as a read-only click.
            snap = await self._snapshot(session)
            elements: list[dict[str, Any]] = list(snap.elements) if snap is not None else []
            mutating = is_mutating(node, kind=action, elements=elements)
            # ``press`` with Enter (the default key) submits a focused form just
            # like ``submit``. Gate the submit-like keys instead of every key so
            # harmless presses such as Tab or Escape stay read-only. Inspect the
            # final key token: "Shift+Enter" still presses Enter, and a blank
            # value such as " " presses Space.
            if action is ActionKind.PRESS:
                raw_key = value or "Enter"
                final_key = raw_key.split("+")[-1].strip().lower()
                if final_key in {"", "enter", "return", "numpadenter", "space"}:
                    mutating = True
            # Typing into a password/token field is sensitive even when the
            # caller did not set the flag: the value must be held server-side,
            # gated by approval, and never echoed in the preview.
            secret_target = action is ActionKind.TYPE and _node_touches_secret(node, elements)
            if secret_target:
                sensitive = True
                warnings.append("target is a secret field; value is held server-side and never echoed back")
            if action in ALWAYS_APPROVAL_ACTIONS:
                # Every click and every submit is approval-gated. The label
                # list only classifies the action for the operator; it never
                # decides whether one is gated.
                mutating = True
            elif action not in READ_ONLY_ACTIONS and not mutating and not sensitive:
                # An action that is not read-only and not obviously mutating is
                # still gated when the caller explicitly asks to allow it.
                mutating = allow_mutation
            requires_approval = bool(sensitive or mutating or verification is not None)
            if sensitive and not secret_target:
                warnings.append("value is held server-side and never echoed back")

            if action is ActionKind.TYPE and value:
                if session.typed_bytes + _byte_len(value) > self._max_typed():
                    raise BrowserBudgetExceeded(
                        f"typed-bytes budget exhausted ({session.typed_bytes}/{self._max_typed()}); "
                        "this action would add "
                        f"{_byte_len(value)} bytes",
                        code=None,
                    )
            if session.actions >= self._max_actions():
                raise BrowserBudgetExceeded(
                    f"action budget exhausted ({self._max_actions()}); start a new session",
                    code=None,
                )

            # Prefer the observation's document identity: a real Playwright page
            # carries it in the engine's state, not as page attributes, so
            # reading ``page`` alone left both values empty and made the
            # generation check a no-op in the real browser.
            document_id = str(getattr(snap, "document_id", "") or getattr(session.page, "document_id", "") or "")
            generation = int(getattr(snap, "generation", 0) or getattr(session.page, "generation", 0) or 0)
            origin = _origin_of(str(getattr(session.page, "url", "") or ""))
            verification_hash = _verification_hash(verification)
            snap_hash = getattr(snap, "dom_hash", "") if snap is not None else ""
            dom_hash = str(snap_hash or getattr(session.page, "dom_hash", "") or "")
            action_hash = _digest(
                tenant,
                session.session_id,
                action.value,
                node,
                value if not sensitive else hashlib.sha256(value.encode()).hexdigest(),
                document_id,
                str(generation),
                str(session.epoch),
                origin,
                verification_hash,
                dom_hash,
            )
            approval_id = None
            expiry = None
            if requires_approval:
                approval_id = "ap_" + secrets.token_hex(12)
                expiry = self._clock() + self._ttl()
                session.pending_approval = {
                    "approval_id": approval_id,
                    "action_hash": action_hash,
                    "expiry": expiry,
                    "kind": action.value,
                    "node": node,
                }

            session.pending[action_hash] = _Prepared(
                action_hash=action_hash,
                kind=action,
                node=node,
                value=value,
                sensitive=sensitive,
                requires_approval=requires_approval,
                document_id=document_id,
                generation=generation,
                approval_id=approval_id,
                expiry=expiry,
                verification=verification,
                created_at=self._clock(),
                lease_epoch=session.epoch,
                origin=origin,
                verification_hash=verification_hash,
                dom_hash=dom_hash,
            )

            preview: dict[str, Any] = {
                "kind": action.value,
                "node": node,
                "value_length": len(value),
                "sensitive": sensitive,
                "mutating": mutating,
                "url": redact_url(str(getattr(session.page, "url", "") or "")),
            }
            if not sensitive and value:
                preview["value"] = value
            if verification is not None:
                preview["verification"] = verification.to_dict()

            self._record_activity(
                tenant,
                "approval_requested" if requires_approval else "action_prepared",
                session_id=session.session_id,
                url=preview["url"],
                summary=f"{action.value} {node or '(page)'}",
                kind=action.value,
                node=node,
                detail=_action_detail(action, node, value, sensitive=bool(sensitive)),
                intent=_action_intent(node, action),
                sensitive=bool(sensitive),
                requires_approval=bool(requires_approval),
                mutating=bool(mutating),
                value_excerpt="" if sensitive else value,
            )
            return PreparedAction(
                status="waiting_approval" if requires_approval else "prepared",
                action_hash=action_hash,
                kind=action.value,
                node=node,
                approval_id=approval_id,
                expiry=expiry,
                preview=preview,
                requires_approval=requires_approval,
                document_id=document_id,
                generation=generation,
                warnings=warnings,
            )

    async def execute_action(
        self,
        tenant: str,
        session_id: str,
        lease: str,
        approval_id: str | None = None,
        action_hash: str | None = None,
    ) -> ActionResult:
        """Dispatch a previously prepared action and verify its post-condition.

        Order matters and is part of the contract: lease, freshness, hash,
        approval, expiry. A stale hash must report a stale element rather than
        a generic rejection, because the caller's fix is different.
        """
        session = await self._resolve(tenant, session_id, lease)
        async with session.lock:
            if session.closed:
                raise BrowserSessionClosed(
                    f"browser session {session_id!r} is no longer open",
                    code=None,
                )
            self._check_not_handed_off(session, "dispatching actions")
            if not action_hash:
                raise BrowserActionRejected(
                    "action_hash is required; call browser_action_prepare first",
                    code=None,
                )
            prepared = session.pending.get(action_hash)
            if prepared is None:
                raise BrowserActionRejected(
                    "unknown action_hash for this session; prepare the action again",
                    code=None,
                )

            live = await self._snapshot(session)
            if live is not None:
                generation = int(getattr(live, "generation", 0) or 0)
                document_id = str(getattr(live, "document_id", "") or "")
            else:
                generation = int(getattr(session.page, "generation", 0) or 0)
                document_id = str(getattr(session.page, "document_id", "") or "")
            if prepared.generation != generation or prepared.document_id != document_id:
                session.pending.pop(action_hash, None)
                session.pending_approval = None
                raise BrowserStaleElement(
                    "the page changed after this action was prepared; observe and prepare it again",
                    code=None,
                )

            # The ticket is bound to the owner generation and the origin it was
            # consented against. A lease rotation or a navigation to another
            # origin must invalidate it, otherwise the consent outlives the
            # thing the approver actually looked at.
            if prepared.lease_epoch != session.epoch:
                session.pending.pop(action_hash, None)
                session.pending_approval = None
                raise BrowserActionRejected(
                    "the session ownership epoch changed after this action was prepared; prepare it again",
                    code=None,
                )
            current_origin = _origin_of(str(getattr(session.page, "url", "") or ""))
            if prepared.origin != current_origin:
                session.pending.pop(action_hash, None)
                session.pending_approval = None
                raise BrowserActionRejected(
                    "the page origin changed after this action was prepared; prepare it again",
                    code=None,
                )
            if prepared.verification_hash != _verification_hash(prepared.verification):
                session.pending.pop(action_hash, None)
                session.pending_approval = None
                raise BrowserActionRejected(
                    "the verification predicate changed after this action was prepared; prepare it again",
                    code=None,
                )
            if prepared.dom_hash:
                # Same document, same generation, different DOM: the node the
                # approver consented to is not guaranteed to be the one that
                # would receive the click any more. Fail closed when the live
                # document cannot be re-read or carries no digest: an
                # unreadable page must not let a prepared action through.
                live_hash = str(getattr(live, "dom_hash", "") or "") if live is not None else ""
                if not live_hash or live_hash != prepared.dom_hash:
                    session.pending.pop(action_hash, None)
                    session.pending_approval = None
                    raise BrowserStaleElement(
                        "the page content changed or could not be re-read after this action "
                        "was prepared; observe and prepare it again",
                        code=None,
                    )

            if prepared.requires_approval:
                approval = session.pending_approval or {}
                if not approval_id:
                    raise BrowserActionRejected(
                        "this action requires approval; pass the approval_id returned by prepare",
                        code=None,
                    )
                if not _token_matches(str(approval.get("approval_id", "")), approval_id):
                    raise BrowserActionRejected(
                        "approval_id does not match the pending approval for this action",
                        code=None,
                    )
                if not _token_matches(str(approval.get("action_hash", "")), action_hash):
                    raise BrowserActionRejected(
                        "approval_id was issued for a different action",
                        code=None,
                    )
                if prepared.expiry is not None and self._clock() > prepared.expiry:
                    raise BrowserActionExpired(
                        f"approval expired after {self._ttl():.0f}s; prepare the action again",
                        code=None,
                    )

            if prepared.kind is ActionKind.TYPE and prepared.value:
                if session.typed_bytes + _byte_len(prepared.value) > self._max_typed():
                    raise BrowserBudgetExceeded(
                        "typed-bytes budget exhausted before dispatch",
                        code=None,
                    )
            # The action cap has to be enforced at dispatch, not only at
            # prepare. Prepare does not increment the counter, so a caller who
            # prepared while under the cap can otherwise queue an unbounded
            # number of actions and dispatch them all afterwards.
            if session.actions >= self._max_actions():
                raise BrowserBudgetExceeded(
                    f"action budget exhausted ({self._max_actions()}); start a new session",
                    code=None,
                )

            # Recovery journal: record the intent before any remote effect can
            # happen. If the journal is enabled but cannot be written, refusing
            # the dispatch is safer than creating an untracked effect. Nothing
            # sensitive enters the journal; see ``browser/journal.py``.
            journal = self.journal
            if self._journal_required and journal is None:
                raise BrowserActionRejected(
                    "the browser journal is enabled but unavailable; refusing to dispatch an untracked action",
                    code=None,
                )
            effect_id: str | None = None
            if journal is not None:
                try:
                    effect_id = journal.effect_intent(
                        tenant=tenant,
                        session_id=session_id,
                        action_hash=str(action_hash),
                        kind=prepared.kind.value,
                        node=prepared.node,
                        origin=current_origin,
                        url=str(getattr(session.page, "url", "") or ""),
                        sensitive=prepared.sensitive,
                        requires_approval=prepared.requires_approval,
                        has_predicate=(prepared.verification is not None and not prepared.verification.is_empty()),
                    )
                except Exception as exc:
                    raise BrowserActionRejected(
                        f"could not journal the action before dispatch ({type(exc).__name__}); refusing to dispatch it",
                        code=None,
                    ) from exc

            session.actions += 1
            if prepared.kind is ActionKind.TYPE:
                session.typed_bytes += _byte_len(prepared.value)
            session.pending.pop(action_hash, None)
            if prepared.requires_approval:
                session.pending_approval = None

            try:
                await self.adapter.act(session.page, prepared.kind, node=prepared.node, value=prepared.value)
                eval_value = (
                    _bounded_eval_result(session.page) if prepared.kind is ActionKind.EVALUATE else None
                )
                session.last_used = self._clock()
                if effect_id is not None and self.journal is not None:
                    try:
                        self.journal.effect_dispatched(effect_id)
                    except Exception:
                        # The intent is already on disk; a missing "dispatched"
                        # marker still recovers as uncertain if the process dies.
                        pass
                observation = await self.adapter.observe(session.page, max_chars=self._max_text())
                self._verify_landing(session, observation)
                observation = self._annotate(observation)

                # A click can start a fetch that swaps the page a few hundred
                # milliseconds later. Polling a bounded window for the predicate
                # is the difference between observing a delayed effect and
                # calling a completed action unverified because it was read too
                # early.
                if (
                    observation.challenge
                    or prepared.verification is None
                    or prepared.verification.is_empty()
                    or self._verify(prepared.verification, observation)[0]
                ):
                    pass
                else:
                    deadline = time.monotonic() + self._verify_timeout()
                    while time.monotonic() < deadline:
                        await asyncio.sleep(0.1)
                        observation = await self.adapter.observe(session.page, max_chars=self._max_text())
                        self._verify_landing(session, observation)
                        observation = self._annotate(observation)
                        if observation.challenge or self._verify(prepared.verification, observation)[0]:
                            break

                evidence = [
                    f"action={prepared.kind.value}",
                    f"node={prepared.node or '(none)'}",
                    f"url={observation.url}",
                    f"document={observation.document_id}",
                    f"generation={observation.generation}",
                ]
                if observation.challenge:
                    challenge_evidence = ["challenge=detected"]
                    vendor = str(getattr(observation, "challenge_vendor", "") or "")
                    if vendor:
                        challenge_evidence.append(f"challenge_vendor={vendor}")
                    result = ActionResult(
                        dispatched=True,
                        verified=False,
                        semantic_status="blocked",
                        kind=prepared.kind.value,
                        node=prepared.node,
                        url=observation.url,
                        title=observation.title,
                        evidence=evidence + challenge_evidence,
                        warnings=["a bot wall or challenge was detected; the action did not prove success"]
                        + list(observation.warnings),
                        injection=list(observation.injection),
                        eval_result=eval_value,
                    )
                else:
                    verified, reason = self._verify(prepared.verification, observation)
                    if prepared.verification is None:
                        warnings = ["no verification predicate supplied; dispatch is unverified"]
                    elif verified:
                        warnings = []
                    else:
                        warnings = [f"post-condition not observed: {reason}"]
                    result = ActionResult(
                        dispatched=True,
                        verified=verified,
                        semantic_status="ok" if verified else "unverified",
                        kind=prepared.kind.value,
                        node=prepared.node,
                        url=observation.url,
                        title=observation.title,
                        evidence=evidence + ([f"verified={reason}"] if verified else []),
                        warnings=warnings + list(observation.warnings),
                        injection=list(observation.injection),
                        eval_result=eval_value,
                    )
            except asyncio.CancelledError:
                # Cancellation between dispatch and observation is exactly the
                # ambiguous case: the remote system may already have applied the
                # effect. Mark it uncertain; never replay on restart.
                self._journal_effect_outcome(effect_id, "uncertain", False, True)
                self._record_activity(
                    tenant,
                    "action_uncertain",
                    session_id=session.session_id,
                    url=str(getattr(session.page, "url", "") or ""),
                    summary=f"{prepared.kind.value} cancelled after dispatch; outcome uncertain",
                    kind=prepared.kind.value,
                    node=prepared.node,
                    detail=_action_detail(
                        prepared.kind, prepared.node, prepared.value, sensitive=bool(prepared.sensitive)
                    ),
                    intent=_action_intent(prepared.node, prepared.kind),
                )
                raise
            except (BrowserStaleElement, BrowserActionRejected, ValueError, TypeError) as exc:
                # The adapter refused locally before touching the remote page
                # (for example an unresolved snapshot ref). This is a clean
                # failure, not a possibly-committed effect, so it must not gate
                # the tenant behind review.
                self._journal_effect_outcome(effect_id, "failed", False, False)
                self._record_activity(
                    tenant,
                    "error",
                    session_id=session.session_id,
                    url=str(getattr(session.page, "url", "") or ""),
                    summary=f"{prepared.kind.value} failed before the page changed: {type(exc).__name__}",
                    kind=prepared.kind.value,
                    node=prepared.node,
                    detail=_action_detail(
                        prepared.kind, prepared.node, prepared.value, sensitive=bool(prepared.sensitive)
                    ),
                    intent=_action_intent(prepared.node, prepared.kind),
                )
                raise
            except Exception as exc:
                self._journal_effect_outcome(effect_id, "uncertain", False, True)
                self._record_activity(
                    tenant,
                    "action_uncertain",
                    session_id=session.session_id,
                    url=str(getattr(session.page, "url", "") or ""),
                    summary=f"{prepared.kind.value} failed after dispatch: {type(exc).__name__}",
                    kind=prepared.kind.value,
                    node=prepared.node,
                    detail=_action_detail(
                        prepared.kind, prepared.node, prepared.value, sensitive=bool(prepared.sensitive)
                    ),
                    intent=_action_intent(prepared.node, prepared.kind),
                )
                raise

            self._journal_effect_outcome(
                effect_id,
                result.semantic_status,
                result.verified,
                result.dispatched,
            )
            session.last_action = {
                "kind": prepared.kind.value,
                "node": prepared.node,
                "status": result.semantic_status,
                "verified": bool(result.verified),
                "dispatched": bool(result.dispatched),
                "approved": bool(approval_id),
                "url": str(result.url or getattr(session.page, "url", "") or ""),
                "title": str(result.title or ""),
            }
            self._record_activity(
                tenant,
                "challenge" if result.semantic_status == "blocked" else "action_executed",
                session_id=session.session_id,
                url=str(result.url or getattr(session.page, "url", "") or ""),
                summary=(
                    f"{prepared.kind.value} {prepared.node or '(page)'} -> {result.semantic_status}"
                    + (" (approved)" if approval_id else "")
                ),
                kind=prepared.kind.value,
                node=prepared.node,
                detail=_action_detail(
                    prepared.kind, prepared.node, prepared.value, sensitive=bool(prepared.sensitive)
                ),
                intent=_action_intent(prepared.node, prepared.kind),
                value_excerpt="" if prepared.sensitive else prepared.value,
                status=result.semantic_status,
                verified=bool(result.verified),
                dispatched=bool(result.dispatched),
                approved=bool(approval_id),
                sensitive=bool(prepared.sensitive),
                challenge_vendor=str(getattr(observation, "challenge_vendor", "") or ""),
            )
            return result

    def _journal_effect_outcome(
        self,
        effect_id: str | None,
        status: str,
        verified: bool,
        dispatched: bool,
    ) -> None:
        """Best-effort terminal update. The intent record still recovers the
        effect as uncertain if this write is lost."""
        if effect_id is None or self.journal is None:
            return
        try:
            self.journal.effect_outcome(
                effect_id,
                status=status,
                verified=verified,
                dispatched=dispatched,
            )
        except Exception:
            pass

    @staticmethod
    def _verify(
        predicate: VerificationPredicate | None,
        observation: PageObservation,
    ) -> tuple[bool, str]:
        if predicate is None or predicate.is_empty():
            return False, "no predicate"
        checks: list[tuple[str, bool]] = []
        if predicate.text_contains:
            checks.append(
                (f"text_contains={predicate.text_contains!r}", predicate.text_contains in (observation.text or ""))
            )
        if predicate.url_contains:
            checks.append(
                (f"url_contains={predicate.url_contains!r}", predicate.url_contains in (observation.url or ""))
            )
        if predicate.selector_present:
            found = any(
                (item.get("selector") == predicate.selector_present) or (item.get("ref") == predicate.selector_present)
                for item in observation.elements
            )
            checks.append((f"selector_present={predicate.selector_present!r}", found))
        if not checks:
            return False, "empty predicate"
        passed = all(ok for _, ok in checks)
        summary = ", ".join(f"{name}={'hit' if ok else 'miss'}" for name, ok in checks)
        return passed, summary

    async def close(self, tenant: str, session_id: str, lease: str) -> dict[str, Any]:
        session = await self._resolve(tenant, session_id, lease)
        await self._discard(session)
        return {"status": "closed", "session_id": session_id, "released": True}

    async def close_all(self, tenant: str) -> dict[str, Any]:
        async with self._lock:
            live = [s for (owner, _), s in self._sessions.items() if owner == tenant]
        for session in live:
            await self._discard(session)
        return {"status": "closed", "closed": len(live)}

    async def shutdown(self) -> None:
        """Close every session and the shared browser process."""
        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.closed = True
            try:
                await self.adapter.close_page(session.page)
            except Exception:
                pass
        try:
            await self.adapter.close()
        except Exception:
            pass
        self._closed = True
