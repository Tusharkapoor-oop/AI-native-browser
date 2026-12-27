"""Public error contract."""

from __future__ import annotations

from enum import StrEnum


class ErrCode(StrEnum):
    BAD_INPUT = "bad_input"
    BLOCKED_URL = "blocked_url"
    DNS = "dns_error"
    TIMEOUT = "timeout"
    TOO_LARGE = "too_large"
    HTTP = "http_error"
    UNSUPPORTED = "unsupported_type"
    EXTRACT = "extract_failed"
    PARSE = "parse_failure"
    PAYWALL = "paywall"
    CAPTCHA = "captcha"
    PROVIDER = "provider_error"
    NO_PROVIDER = "no_provider"
    ROBOTS = "robots_denied"
    BUDGET = "budget_exhausted"
    CACHE = "cache_error"
    INTERNAL = "internal_error"
    # --- agent browser ----------------------------------------------------
    BROWSER_DISABLED = "browser_disabled"
    BROWSER_SESSION_CLOSED = "browser_session_closed"
    BROWSER_LEASE = "browser_lease_invalid"
    BROWSER_DOMAIN = "browser_domain_blocked"
    BROWSER_BUDGET = "browser_budget_exceeded"
    BROWSER_ACTION = "browser_action_rejected"
    BROWSER_EXPIRED = "browser_action_expired"
    BROWSER_STALE = "browser_stale_element"


class WebLensError(Exception):
    """Base error carrying a stable machine code and a short human message."""

    code: ErrCode = ErrCode.INTERNAL

    def __init__(self, message: str, *, code: ErrCode | None = None, retryable: bool = False):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.retryable = retryable

    def as_dict(self) -> dict[str, object]:
        return {
            "status": "error",
            "err": str(self.code),
            "msg": self.message[:300],
            "retry": self.retryable,
        }


class BlockedURLError(WebLensError):
    code = ErrCode.BLOCKED_URL


class FetchError(WebLensError):
    code = ErrCode.HTTP

    def __init__(
        self,
        message: str,
        *,
        code: ErrCode | None = None,
        retryable: bool = False,
        status: int | None = None,
        block_type: str | None = None,
    ):
        super().__init__(message, code=code, retryable=retryable)
        self.status = status
        self.block_type = block_type


class CaptchaError(WebLensError):
    code = ErrCode.CAPTCHA

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        block_type: str | None = None,
    ):
        super().__init__(message, code=ErrCode.CAPTCHA, retryable=retryable)
        self.block_type = block_type


class ProviderError(WebLensError):
    code = ErrCode.PROVIDER


class ProviderReplyError(ProviderError):
    """A model-provider failure whose message is a fixed, safe reason.

    The browser decision adapter raises this (still a :class:`ProviderError`)
    for malformed replies and HTTP failures. Its message is a template built
    by this package - never model output, page text or credentials - so the
    decision loop may repeat it in its summary. Any other ``ProviderError``
    keeps only its type name there.
    """


# --- agent browser -------------------------------------------------------------
# These are the only errors the browser runtime raises. Every one of them maps to
# a stable MCP error code so a caller can branch on failure without parsing text.


class BrowserError(WebLensError):
    """Base for every governed-browser failure."""

    code = ErrCode.BROWSER_ACTION


class BrowserDisabled(BrowserError):
    code = ErrCode.BROWSER_DISABLED


class BrowserSessionClosed(BrowserError):
    code = ErrCode.BROWSER_SESSION_CLOSED


class BrowserInvalidLease(BrowserError):
    code = ErrCode.BROWSER_LEASE


class BrowserDomainBlocked(BrowserError):
    code = ErrCode.BROWSER_DOMAIN


class BrowserBudgetExceeded(BrowserError):
    code = ErrCode.BROWSER_BUDGET


class BrowserActionRejected(BrowserError):
    code = ErrCode.BROWSER_ACTION


class BrowserActionExpired(BrowserError):
    code = ErrCode.BROWSER_EXPIRED


class BrowserStaleElement(BrowserError):
    code = ErrCode.BROWSER_STALE


def resolve_budget(
    requested: int | None,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """Return an explicit budget, rejecting requests too small for provenance.

    Silently raising a caller's budget would break the promise that ``max_tokens``
    is an upper bound, so values below the documented floor are a bad input.
    """
    if requested is None:
        return max(minimum, min(maximum, default))
    if requested < minimum:
        raise WebLensError(
            f"max_tokens must be >= {minimum} for this tool",
            code=ErrCode.BAD_INPUT,
        )
    return min(maximum, requested)
