"""Action policy for the agentic browser.

An autonomous browser is only as safe as the gate in front of it. This module
answers three questions before any action runs:

1. May the browser navigate to this URL at all?
2. May it leave the caller-approved domain scope?
3. Is this action read-only, or does it mutate something the operator should
   approve first?

The defaults are deliberately conservative: private networks are refused,
navigation is confined to the scope the caller declared, and any action that
could spend money, delete data, or send a message is treated as mutating.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..errors import BlockedURLError
from ..net.ssrf import BLOCKED_HOSTNAMES, BLOCKED_IPS, BLOCKED_SUFFIXES
from ..urls import registrable_domain

# Ports a public site is realistically served on. Anything else is refused so a
# page cannot pivot the browser onto an internal service.
_ALLOWED_PORTS = {80, 443, 8080, 8443, 3000, 5000, 8000}

# Words that, when they appear in an accessible name or href, mark an action as
# state-changing. This is a heuristic: it errs toward asking for approval.
_MUTATING_WORDS = frozenset(
    {
        "buy",
        "purchase",
        "checkout",
        "pay",
        "order",
        "subscribe",
        "donate",
        "transfer",
        "send",
        "submit",
        "delete",
        "remove",
        "cancel",
        "unsubscribe",
        "confirm",
        "publish",
        "post",
        "tweet",
        "comment",
        "invite",
        "accept",
        "approve",
        "sign up",
        "register",
        "book",
        "reserve",
        "apply",
        "upload",
        "grant",
        "revoke",
        "reset",
        "deactivate",
    }
)

# Actions that never mutate remote state.
_READ_ONLY_ACTIONS = frozenset(
    {
        "navigate",
        "scroll",
        "hover",
        "wait",
        "back",
        "forward",
        "reload",
        "read",
        "extract",
        "screenshot",
        "tabs",
        "close_tab",
        "press",
    }
)

_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""
    mutating: bool = False
    requires_approval: bool = False


@dataclass(slots=True)
class ActionPolicy:
    """Scope and mutation rules for one browser session."""

    allowed_domains: list[str] = field(default_factory=list)
    allow_private: bool = False
    allow_mutation: bool = False
    max_pages: int = 40

    def _domain_ok(self, host: str) -> bool:
        if not self.allowed_domains:
            return True
        target = host.lower().strip(".")
        target_base = registrable_domain(target)
        for raw in self.allowed_domains:
            want = raw.lower().strip().strip(".")
            if not want:
                continue
            if target == want or target.endswith("." + want):
                return True
            if target_base and target_base == registrable_domain(want):
                return True
        return False

    def check_url(self, url: str) -> PolicyDecision:
        """Refuse non-http schemes, private destinations and out-of-scope hosts."""
        try:
            parts = urlsplit(url)
        except ValueError:
            return PolicyDecision(False, "unparseable_url")
        if parts.scheme not in {"http", "https"}:
            return PolicyDecision(False, f"scheme_not_allowed:{parts.scheme or 'none'}")
        host = (parts.hostname or "").lower().strip(".")
        if not host:
            return PolicyDecision(False, "missing_host")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if port not in _ALLOWED_PORTS:
            return PolicyDecision(False, f"port_not_allowed:{port}")
        if host in BLOCKED_HOSTNAMES or host in BLOCKED_IPS:
            return PolicyDecision(False, "blocked_host")
        if any(host.endswith(suffix) for suffix in BLOCKED_SUFFIXES):
            return PolicyDecision(False, "blocked_host_suffix")
        if not self.allow_private:
            private = self._private_reason(host)
            if private:
                return PolicyDecision(False, private)
        if not self._domain_ok(host):
            return PolicyDecision(False, f"out_of_scope:{host}")
        return PolicyDecision(True)

    def _private_reason(self, host: str) -> str:
        literal = self._as_ip(host)
        if literal is not None:
            return "" if self._public_ip(literal) else "private_address"
        if host == "localhost":
            return "private_address"
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except OSError:
            # Unresolvable is not proof of safety, but the navigation itself will
            # fail; leave the decision to the network layer.
            return ""
        for info in infos:
            addr = str(info[4][0])
            parsed = self._as_ip(addr)
            if parsed is None:
                continue
            if not self._public_ip(parsed):
                return "private_address"
        return ""

    @staticmethod
    def _as_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        try:
            return ipaddress.ip_address(value)
        except ValueError:
            return None

    @staticmethod
    def _public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            return False
        if str(ip) in BLOCKED_IPS:
            return False
        return not any(ip in net for net in _PRIVATE_NETWORKS)

    def check_action(
        self,
        action: str,
        *,
        target_name: str = "",
        target_href: str = "",
        input_type: str = "",
    ) -> PolicyDecision:
        """Decide whether an action is read-only, mutating, or forbidden."""
        base = action.split(":", 1)[0].strip().lower()
        if base in _READ_ONLY_ACTIONS:
            if base == "press" and target_name.strip().lower() in {"enter", "return"}:
                return PolicyDecision(True, "submit_via_enter", mutating=True, requires_approval=True)
            return PolicyDecision(True, "read_only")
        if base in {"type", "select"}:
            # Typing is not inherently mutating; submitting is. The gate treats
            # it as read-only so a model can fill a form it will later submit.
            return PolicyDecision(True, "input")
        if base in {"click", "submit"}:
            probe = f"{target_name} {target_href}".lower()
            mutating = input_type == "submit" or any(word in probe for word in _MUTATING_WORDS)
            if mutating and not self.allow_mutation:
                return PolicyDecision(
                    True,
                    "mutation_requires_approval",
                    mutating=True,
                    requires_approval=True,
                )
            return PolicyDecision(True, "mutating_allowed" if mutating else "read_only", mutating=mutating)
        return PolicyDecision(False, f"unknown_action:{action}")

    def guard_url(self, url: str) -> None:
        decision = self.check_url(url)
        if not decision.allowed:
            raise BlockedURLError(f"navigation blocked: {decision.reason}")
