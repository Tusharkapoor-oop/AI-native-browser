"""Secret redaction for browser observations.

An observation is not only shown to a model. It also reaches the dashboard,
the evidence list, the job summary and the logs. Anything a page puts into a
field the agent is expected to copy - a password box, a token in the query
string - crosses every one of those boundaries at once, so it has to be
redacted at the source rather than at each consumer.

Two rules drive the module:

* **Redact at the boundary, once.** The runtime calls :func:`redact_url` and
  :func:`is_secret_element` on every observation, so a new adapter, a new
  tool or a future background job cannot forget to do it.
* **Redact only what is recognisably secret.** Silently rewriting ordinary
  page text is a correctness bug: an agent that is told a field is empty
  will act on that. A password box becomes ``REDACTED``; a search box keeps
  its text.

The URL policy is the one the fetch client already applies, so a URL is
redacted the same way whether it arrived through ``extract_url`` or through a
browser navigation. There is one list of secret query parameters in this
codebase, not two that drift apart.
"""

from __future__ import annotations

import re
from typing import Any

from ..net.client import redact_url

__all__ = [
    "REDACTED",
    "is_secret_autocomplete",
    "is_secret_element",
    "redact_url",
    "redact_values",
]

REDACTED = "REDACTED"

# Input types that hold a credential. ``password`` is the obvious one; the
# others hold payment and one-time codes that are just as unrecoverable.
_SECRET_INPUT_TYPES = frozenset({"password"})

# Name fragments that mark a field as secret even when the input type says
# nothing (a ``type="text"`` box can still be a passphrase field).
_SECRET_NAME_TOKENS = (
    "password",
    "passwd",
    "secret",
    "apikey",
    "api-key",
    "access-token",
    "accesstoken",
    "refresh-token",
    "refreshtoken",
    "session-key",
    "private-key",
    "otp",
    "one-time-code",
    "onetimecode",
    "2fa",
    "mfa",
    "cvv",
    "cvc",
    "security-code",
    "securitycode",
    "card-number",
    "cardnumber",
    "cc-number",
    "ccnumber",
    "pin",
    "authorization",
    "credit-card",
    "creditcard",
)

_SECRET_AUTOCOMPLETE = frozenset(
    {
        "current-password",
        "new-password",
        "one-time-code",
        "cc-number",
        "cc-csc",
        "cc-exp",
    }
)


def is_secret_element(element: Any) -> bool:
    """True when a snapshot element describes a field that holds a secret.

    ``element`` is the dict form of an ``ElementRef``, as it appears in an
    observation. An element the runtime does not recognise is not secret: the
    conservative direction here matters. Redacting a harmless field would
    make the agent think a page state it can see is empty, which is worse than
    the reverse.
    """
    if not isinstance(element, dict):
        return False
    input_type = str(element.get("input_type") or "").strip().lower()
    if input_type in _SECRET_INPUT_TYPES:
        return True
    autocomplete = str(element.get("autocomplete") or "").strip().lower()
    if autocomplete in _SECRET_AUTOCOMPLETE:
        return True
    for key in ("name", "id", "selector", "placeholder"):
        raw = str(element.get(key) or "").strip().lower()
        if not raw:
            continue
        # Compare on a normalised token so "userPassword", "user-password"
        # and "user_password" all reach the same conclusion.
        normalized = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
        if not normalized:
            continue
        parts = normalized.split("-")
        for token in _SECRET_NAME_TOKENS:
            token_parts = token.split("-")
            if len(token_parts) == 1:
                if token_parts[0] in parts:
                    return True
                continue
            # A multi-word token only counts when its words appear together.
            # Matching any single part would make "card-number" mark every
            # "Order number" field as secret, and an over-redacted field tells
            # the agent a value it can see is empty.
            width = len(token_parts)
            for start in range(len(parts) - width + 1):
                if parts[start : start + width] == token_parts:
                    return True
    return False


def is_secret_autocomplete(value: str) -> bool:
    """True when an ``autocomplete`` token marks a secret field.

    Split out because the snapshot builder inspects the raw attribute on the
    DOM element, before it has an ``ElementRef`` dict to pass along.
    """
    return str(value or "").strip().lower() in _SECRET_AUTOCOMPLETE


def redact_values(text: str, values: list[str] | tuple[str, ...]) -> str:
    """Replace any known typed value appearing in ``text`` with ``REDACTED``.

    Drivers sometimes echo the value they were asked to type inside an error
    message. Error text is persisted in the task journal, which promises never
    to store typed values, so it is scrubbed before it crosses that boundary.
    Longest values are replaced first so a short value cannot split a longer
    secret into something that no longer matches.
    """
    out = str(text or "")
    for value in sorted({str(v) for v in values if v}, key=len, reverse=True):
        out = out.replace(value, REDACTED)
    return out
