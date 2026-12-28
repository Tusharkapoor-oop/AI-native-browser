"""Request and cosmetic ad/tracker blocking for the opt-in browser.

This module is a content filter, not an anti-bot tool. It never bypasses
CAPTCHAs, challenge pages, allowlists, approvals or the egress policy. It only
aborts matching network requests and injects CSS to hide ad slots.

Matching is suffix-based on label boundaries, so ``notdoubleclick.net`` is not
blocked by the built-in ``doubleclick.net`` entry. An explicit allow list takes
precedence over the built-in list, bundled snapshot, extra domains and imported
filter rules.

By default the package bundles a point-in-time snapshot derived from EasyList
and EasyPrivacy: ~94k host rules plus sanitized cosmetic selectors. See
``weblens/data/adblock/NOTICE.md`` for attribution and the data licence
(CC BY-SA 3.0 / GPLv3). The snapshot is local package data; the browser never
downloads filter lists over the network.

In addition, an Adblock Plus / uBlock Origin filter-list subset can be loaded
from local files configured via ``WEBLENS_BROWSER_ADBLOCK_FILTER_LISTS``:
domain and URL network rules, ``@@`` exceptions, ``$important``, common
resource-type, third-party and ``$domain=`` options, regex rules, and
``##`` / ``#@#`` cosmetic rules. Scriptlets and extended CSS are intentionally
ignored.
"""

from __future__ import annotations

import gzip
import json
import re
import zlib
from collections.abc import Iterable, Set
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Curated, conservative suffix list of well-known ad, analytics and tracker
# networks. Kept as a fast built-in floor; the bundled EasyList/EasyPrivacy
# host snapshot adds tens of thousands more hosts on top of it.
DEFAULT_BLOCKED_DOMAINS: tuple[str, ...] = (
    "2mdn.net",
    "adform.net",
    "adhigh.net",
    "adkernel.com",
    "adnxs.com",
    "adnxs-simple.com",
    "adpushup.com",
    "adroll.com",
    "adsafeprotected.com",
    "adservice.google.com",
    "adsrvr.org",
    "ads-twitter.com",
    "adtelligent.com",
    "advertising.com",
    "adtechus.com",
    "adthrive.com",
    "amazon-adsystem.com",
    "amplitude.com",
    "amobee.com",
    "applovin.com",
    "appnexus.com",
    "bat.bing.com",
    "bidswitch.net",
    "bluekai.com",
    "buysellads.com",
    "carbonads.com",
    "casalemedia.com",
    "chartbeat.com",
    "clarity.ms",
    "contextweb.com",
    "crazyegg.com",
    "criteo.com",
    "criteo.net",
    "crwdcntrl.net",
    "demdex.net",
    "dotomi.com",
    "doubleclick.net",
    "ezoic.net",
    "exelator.com",
    "facebook.net",
    "fullstory.com",
    "gemius.pl",
    "google-analytics.com",
    "googleadservices.com",
    "googlesyndication.com",
    "googlesyndication.net",
    "googletagmanager.com",
    "googletagservices.com",
    "heapanalytics.com",
    "hotjar.com",
    "indexww.com",
    "inmobi.com",
    "lijit.com",
    "loopme.me",
    "mathtag.com",
    "mc.yandex.ru",
    "media.net",
    "mgid.com",
    "mixpanel.com",
    "moatads.com",
    "mopub.com",
    "mouseflow.com",
    "nativo.com",
    "openx.net",
    "outbrain.com",
    "parsely.com",
    "pubmatic.com",
    "quantserve.com",
    "revcontent.com",
    "rubiconproject.com",
    "scorecardresearch.com",
    "segment.com",
    "segment.io",
    "sharethrough.com",
    "simpli.fi",
    "smartadserver.com",
    "sonobi.com",
    "sovrn.com",
    "spotxchange.com",
    "taboola.com",
    "teads.tv",
    "tremorhub.com",
    "turn.com",
    "unityads.unity3d.com",
    "vwo.com",
    "yieldlab.net",
    "yieldmo.com",
    "zedo.com",
    "zergnet.com",
)

# Conservative CSS cosmetic selectors: exact class names or clearly ad-specific
# id/attribute prefixes, never a broad ``[id*="ad"]`` pattern that would hide
# unrelated page content (headers, downloads, shadows, ...).
COSMETIC_CSS = (
    ".adsbygoogle,ins.adsbygoogle,"
    "[id^='google_ads'],[id^='div-gpt-ad'],"
    "[id^='ad-slot'],[id^='ad_banner'],[id^='ad-banner'],"
    "[data-ad-slot],"
    ".advertisement,.ad-banner,.ad-wrapper,.ad-slot,.ad-container,"
    ".ad-unit,.ad-placement,.sponsored-ad,.sponsored-content,"
    ".native-ad,.advertorial,"
    "iframe[id^='google_ads_iframe'],iframe[name^='google_ads_iframe'],"
    "iframe[src*='doubleclick.net'],"
    "iframe[src*='googlesyndication.com'],"
    "iframe[src*='amazon-adsystem.com'],"
    "iframe[src*='googletagmanager.com'],"
    "iframe[src*='taboola.com'],"
    "iframe[src*='outbrain.com'],"
    "iframe[src*='criteo']"
    "{display:none!important;}"
)

_STYLE_ID = "weblens-adblock-style"
_SITE_STYLE_ID = "weblens-adblock-site-style"
# Matches the ``<style>`` elements WebLens' own cosmetic-adblock script injects
# into the live document. Kept in sync with the ids above via ``re.escape``.
_COSMETIC_STYLE_RE = re.compile(
    r"<style\b[^>]*\bid\s*=\s*[\"'](?:"
    + re.escape(_STYLE_ID)
    + "|"
    + re.escape(_SITE_STYLE_ID)
    + r")[\"'][^>]*>.*?</style\s*>",
    re.IGNORECASE | re.DOTALL,
)
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_SPLIT_RE = re.compile(r"[\s,;]+")
_FILTER_PATH_SPLIT_RE = re.compile(r"[\r\n;,]+")
# ``:`` is needed for resource names such as ``$rewrite=abp-resource:blank-js``.
_OPTIONS_RE = re.compile(r"^[A-Za-z0-9_~=,|.:-]+$")
_TOKEN_SPLIT_RE = re.compile(r"[*^|]+")
_TOKEN_CHARS_RE = re.compile(r"[A-Za-z0-9_./%=&@?:-]+")

MAX_FILTER_LIST_BYTES = 10 * 1024 * 1024
MAX_FILTER_LINES = 200_000
# Generic network rules are matched through a 4-character token prefix index
# (see ``_GenericRuleIndex``), so the cap can cover complete mainstream lists
# (EasyList + EasyPrivacy + uBO + PGL load ~5.8k generic rules) without paying
# a linear scan per request.
MAX_GENERIC_RULES = 10_000
_GENERIC_TOKEN_PREFIX_LEN = 4
MAX_REGEX_RULES = 1_000
MAX_EXCEPTION_RULES = 3_000
MAX_GENERIC_COSMETIC = 20_000
MAX_DOMAIN_COSMETIC = 20_000
MAX_COSMETIC_EXCEPTIONS = 5_000
MAX_SELECTORS_PER_DOMAIN = 200
MAX_SELECTOR_LENGTH = 500
MAX_REGEX_LENGTH = 300
MAX_REGEX_CACHE = 32_768
MAX_COSMETIC_CACHE = 1_024
MAX_RULES_PER_HOST = 500
_MIN_TOKEN_LENGTH = 3

_BUNDLED_DIR = ("data", "adblock")
_BUNDLED_HOSTS = "hosts.txt.gz"
_BUNDLED_COSMETIC_GENERIC = "cosmetic_generic.txt.gz"
_BUNDLED_COSMETIC_DOMAIN = "cosmetic_domain.txt.gz"
_BUNDLED_SNAPSHOT = "snapshot.json"

# Playwright resource types mapped from Adblock Plus / uBlock Origin option
# names. ``frame``, ``doc`` and ``xhr`` are the uBO spellings of
# ``subdocument``, ``document`` and ``xmlhttprequest``.
_ALL_RESOURCE_TYPES: frozenset[str] = frozenset(
    {
        "document",
        "stylesheet",
        "image",
        "media",
        "font",
        "script",
        "texttrack",
        "xhr",
        "fetch",
        "eventsource",
        "websocket",
        "manifest",
        "other",
    }
)

_TYPE_OPTION_MAP: dict[str, frozenset[str]] = {
    "beacon": frozenset({"other"}),
    "doc": frozenset({"document"}),
    "document": frozenset({"document"}),
    "fetch": frozenset({"fetch"}),
    "font": frozenset({"font"}),
    "frame": frozenset({"document"}),
    "image": frozenset({"image"}),
    "media": frozenset({"media"}),
    "object": frozenset({"other"}),
    "other": frozenset({"other", "manifest", "texttrack", "eventsource"}),
    "ping": frozenset({"other"}),
    "script": frozenset({"script"}),
    "stylesheet": frozenset({"stylesheet"}),
    "subdocument": frozenset({"document"}),
    "websocket": frozenset({"websocket"}),
    "xhr": frozenset({"xhr", "fetch"}),
    "xmlhttprequest": frozenset({"xhr", "fetch"}),
}

# Best-effort second-level public suffix registry used to compute site keys
# for third-party/first-party rules. Covers the structured ccTLD registries
# where registrations sit at the third label (``foo.co.kr`` vs
# ``bar.co.kr``); without the full Public Suffix List this list is a curated
# approximation, not an authority.
_MULTI_PART_SUFFIXES = frozenset(
    {
        "ac.id",
        "ac.il",
        "ac.in",
        "ac.jp",
        "ac.ke",
        "ac.kr",
        "ac.nz",
        "ac.th",
        "ac.uk",
        "ac.za",
        "ad.jp",
        "art.br",
        "asn.au",
        "biz.id",
        "co.ao",
        "co.at",
        "co.bw",
        "co.ck",
        "co.cr",
        "co.hu",
        "co.id",
        "co.il",
        "co.in",
        "co.jp",
        "co.ke",
        "co.kr",
        "co.ls",
        "co.ma",
        "co.mz",
        "co.nz",
        "co.pg",
        "co.rs",
        "co.th",
        "co.tz",
        "co.ug",
        "co.uk",
        "co.uz",
        "co.vi",
        "co.za",
        "co.zm",
        "co.zw",
        "com.ar",
        "com.au",
        "com.bd",
        "com.bn",
        "com.bo",
        "com.br",
        "com.cn",
        "com.co",
        "com.cu",
        "com.do",
        "com.ec",
        "com.eg",
        "com.fj",
        "com.gh",
        "com.gt",
        "com.hk",
        "com.hn",
        "com.ke",
        "com.kh",
        "com.lk",
        "com.mm",
        "com.mx",
        "com.my",
        "com.ng",
        "com.ni",
        "com.np",
        "com.pa",
        "com.pe",
        "com.pg",
        "com.ph",
        "com.pk",
        "com.pr",
        "com.py",
        "com.sb",
        "com.sg",
        "com.sv",
        "com.tr",
        "com.tw",
        "com.ua",
        "com.uy",
        "com.ve",
        "com.vn",
        "com.ws",
        "edu.au",
        "edu.bd",
        "edu.br",
        "edu.cn",
        "edu.co",
        "edu.ec",
        "edu.eg",
        "edu.es",
        "edu.gh",
        "edu.gt",
        "edu.hk",
        "edu.hn",
        "edu.id",
        "edu.in",
        "edu.mx",
        "edu.my",
        "edu.ng",
        "edu.ni",
        "edu.pa",
        "edu.pe",
        "edu.ph",
        "edu.pk",
        "edu.pr",
        "edu.py",
        "edu.sg",
        "edu.sv",
        "edu.tr",
        "edu.tw",
        "edu.uy",
        "edu.ve",
        "edu.vn",
        "edu.za",
        "firm.in",
        "gen.in",
        "go.id",
        "go.jp",
        "go.kr",
        "go.th",
        "gob.ar",
        "gob.ec",
        "gob.gt",
        "gob.hn",
        "gob.mx",
        "gob.ni",
        "gob.pa",
        "gob.pe",
        "gob.sv",
        "gov.au",
        "gov.bd",
        "gov.br",
        "gov.cn",
        "gov.co",
        "gov.ec",
        "gov.eg",
        "gov.gh",
        "gov.il",
        "gov.in",
        "gov.my",
        "gov.ng",
        "gov.pe",
        "gov.ph",
        "gov.pk",
        "gov.pr",
        "gov.py",
        "gov.sg",
        "gov.tr",
        "gov.tw",
        "gov.uk",
        "gov.uy",
        "gov.ve",
        "gov.vn",
        "govt.nz",
        "id.au",
        "idv.tw",
        "in.th",
        "ind.in",
        "info.ke",
        "info.pl",
        "info.vn",
        "ltd.uk",
        "me.uk",
        "mil.br",
        "mil.co",
        "mil.ec",
        "mil.id",
        "mil.in",
        "mil.ng",
        "mil.pe",
        "mil.py",
        "mil.uy",
        "mil.ve",
        "muni.il",
        "ne.jp",
        "net.au",
        "net.bd",
        "net.br",
        "net.cn",
        "net.co",
        "net.cu",
        "net.do",
        "net.ec",
        "net.eg",
        "net.gt",
        "net.hn",
        "net.id",
        "net.in",
        "net.mx",
        "net.my",
        "net.ng",
        "net.ni",
        "net.nz",
        "net.pa",
        "net.pe",
        "net.ph",
        "net.pk",
        "net.pr",
        "net.py",
        "net.sg",
        "net.sv",
        "net.th",
        "net.tw",
        "net.ua",
        "net.uy",
        "net.ve",
        "net.vn",
        "nic.in",
        "nom.co",
        "nom.es",
        "nom.pe",
        "or.id",
        "or.jp",
        "or.ke",
        "or.kr",
        "or.th",
        "org.au",
        "org.bd",
        "org.br",
        "org.cn",
        "org.co",
        "org.ec",
        "org.eg",
        "org.es",
        "org.gh",
        "org.gt",
        "org.hn",
        "org.il",
        "org.in",
        "org.mx",
        "org.my",
        "org.ng",
        "org.ni",
        "org.nz",
        "org.pa",
        "org.pe",
        "org.ph",
        "org.pk",
        "org.pr",
        "org.py",
        "org.sg",
        "org.sv",
        "org.tr",
        "org.tw",
        "org.uk",
        "org.uy",
        "org.ve",
        "org.vn",
        "org.za",
        "per.sg",
        "plc.uk",
        "pp.ru",
        "re.kr",
        "res.in",
        "sch.id",
        "sch.uk",
        "school.nz",
        "tm.ro",
        "web.id",
        "web.za",
    }
)


def _normalize_url_host(host: str) -> str:
    """Lowercase a URL hostname and convert Unicode labels to IDNA ASCII.

    Returns ``""`` for empty or undecodable input. Unlike :func:`normalize_domain`
    this does not reject syntactically unusual hosts: a browser may still load
    them, and filter rules must be matched against whatever the URL parser
    yields. IDNA conversion makes a Unicode URL match the punycode host in a
    filter list (``bücher.example`` -> ``xn--bcher-kva.example``).
    """
    value = str(host or "").strip().lower().strip(".")
    if value and not value.isascii():
        try:
            value = value.encode("idna").decode("ascii")
        except (UnicodeError, ValueError):
            return ""
    return value


def _is_ip_literal(host: str) -> bool:
    """Cheap IPv4/IPv6 literal check; IP hosts never match parent suffixes."""
    return bool(host) and (":" in host or host.replace(".", "").isdigit())


def normalize_domain(entry: str) -> str | None:
    """Return a bare lowercase hostname from a domain or URL entry.

    Accepts ``example.com``, ``*.example.com``, ``https://example.com/path``,
    ``example.com:8080`` and Unicode hostnames (converted to IDNA ASCII).
    Returns ``None`` for an empty or malformed entry so one bad configuration
    item cannot break ad blocking entirely.
    """
    raw = str(entry or "").strip().lower()
    if not raw:
        return None
    # Fast path for the overwhelmingly common bare-host case. Avoids
    # ``urlsplit`` on every one of the tens of thousands of filter-list lines.
    if "://" not in raw and "/" not in raw and "?" not in raw and "#" not in raw:
        host = raw.lstrip("*.").rstrip(".")
        if ":" in host:
            host = host.rsplit(":", 1)[0]
        host = _normalize_url_host(host)
        return host if host and _DOMAIN_RE.fullmatch(host) else None
    try:
        parsed_host = urlsplit(raw).hostname if "://" in raw else urlsplit("//" + raw).hostname
    except ValueError:
        return None
    host = str(parsed_host or "").strip().lower().strip(".")
    if host.startswith("*."):
        host = host[2:]
    host = _normalize_url_host(host)
    if not host or not _DOMAIN_RE.fullmatch(host):
        return None
    return host


def parse_domain_list(raw: str) -> tuple[str, ...]:
    """Parse a comma/whitespace/semicolon-separated domain list."""
    result: list[str] = []
    seen: set[str] = set()
    for token in _SPLIT_RE.split(str(raw or "")):
        domain = normalize_domain(token)
        if domain is not None and domain not in seen:
            seen.add(domain)
            result.append(domain)
    return tuple(result)


def parse_filter_list_paths(raw: str) -> tuple[str, ...]:
    """Parse newline/semicolon/comma-separated local filter-list file paths."""
    result: list[str] = []
    seen: set[str] = set()
    for token in _FILTER_PATH_SPLIT_RE.split(str(raw or "")):
        path = token.strip().strip("\"'")
        if path and path not in seen:
            seen.add(path)
            result.append(path)
    return tuple(result)


# Registry tokens that sit directly under a two-letter ccTLD in unlisted
# shared-registration namespaces (``com.xx``, ``co.xx``, ``org.xx`` ...).
_SHARED_SECOND_LEVEL_LABELS = frozenset(
    {
        "ac",
        "biz",
        "co",
        "com",
        "edu",
        "gen",
        "go",
        "gob",
        "gov",
        "govt",
        "idv",
        "info",
        "mil",
        "ne",
        "net",
        "nic",
        "nom",
        "or",
        "org",
        "sch",
        "web",
    }
)


def _site_key(host: str) -> str:
    host = _normalize_url_host(host)
    if not host or _is_ip_literal(host):
        return host
    labels = host.split(".")
    if len(labels) >= 3:
        last_two = ".".join(labels[-2:])
        if last_two in _MULTI_PART_SUFFIXES:
            return ".".join(labels[-3:])
        # Heuristic for registries missing from the curated set: a shared
        # second-level token under a two-letter ccTLD registers at label three.
        if len(labels[-1]) == 2 and labels[-2] in _SHARED_SECOND_LEVEL_LABELS:
            return ".".join(labels[-3:])
    if len(labels) >= 2:
        return ".".join(labels[-2:])
    return host.strip(".").lower()


def _is_third_party(request_host: str, page_host: str) -> bool | None:
    if not request_host or not page_host:
        return None
    return _site_key(request_host) != _site_key(page_host)


def _translate_adblock_pattern(pattern: str) -> str:
    parts: list[str] = []
    for char in pattern:
        if char == "*":
            parts.append(".*")
        elif char == "^":
            parts.append(r"(?:[^A-Za-z0-9_.%-]|$)")
        else:
            parts.append(re.escape(char))
    return "".join(parts)


def _split_pattern_options(pattern: str) -> tuple[str, str]:
    """Split ``pattern$options`` without treating regex ``$`` anchors as options."""
    index = pattern.rfind("$")
    while index != -1:
        candidate = pattern[index + 1 :]
        if _OPTIONS_RE.fullmatch(candidate) and not pattern[:index].endswith("\\"):
            return pattern[:index], candidate
        index = pattern.rfind("$", 0, index)
    return pattern, ""


def _required_token(pattern: str) -> str:
    """Longest literal substring every match of ``pattern`` must contain."""
    best = ""
    for chunk in _TOKEN_SPLIT_RE.split(pattern):
        for run in _TOKEN_CHARS_RE.findall(chunk):
            if len(run) > len(best):
                best = run
    if len(best) < _MIN_TOKEN_LENGTH:
        return ""
    return best.lower()


_REGEX_PREFILTER_UNSAFE_RE = re.compile(r"[\\\[\]()?{}|]")


def _regex_required_token(source: str) -> str:
    """Longest literal run a regex source must match, when safely derivable.

    Conservative prefilter: only plain patterns without escapes, character
    classes, groups, alternation or counted quantifiers are inspected, so the
    returned substring is always literally present in any match. Patterns with
    such constructs get no token (the shape guard is the primary protection).
    """
    if _REGEX_PREFILTER_UNSAFE_RE.search(source):
        return ""
    best = ""
    for run in re.findall(r"[A-Za-z0-9_-]+", source):
        if len(run) > len(best):
            best = run
    if len(best) < _MIN_TOKEN_LENGTH:
        return ""
    return best.lower()


def _host_candidates(host: str) -> tuple[str, ...]:
    value = _normalize_url_host(host)
    if not value:
        return ()
    if _is_ip_literal(value):
        # An IP address has no parent-domain relationship: ``1.2.3.4`` must
        # not match a rule for ``3.4`` or ``4``.
        return (value,)
    labels = value.split(".")
    return tuple(".".join(labels[index:]) for index in range(len(labels)) if labels[index])


def _valid_selector(selector: str) -> str | None:
    value = str(selector or "").strip()
    if not value or len(value) > MAX_SELECTOR_LENGTH:
        return None
    if any(char in value for char in "{}\r\n\x00;"):
        return None
    lowered = value.lower()
    if (
        value.startswith("+js(")
        or "@import" in lowered
        or "url(" in lowered
        or "expression(" in lowered
        or "/*" in value
    ):
        return None
    return value


_MAX_UNBOUNDED_WILDCARDS = 6


def _regex_shape_ok(pattern: str) -> bool:
    """Reject regex shapes prone to catastrophic backtracking.

    Filter regexes run synchronously inside the browser route handler, so one
    pathological pattern could stall the event loop. Nested quantifiers are
    rejected, adjacent ``.*``/``.+`` wildcards are rejected outright, and a
    pattern may not contain more than ``_MAX_UNBOUNDED_WILDCARDS`` unbounded
    wildcard quantifiers.
    """
    if not pattern or len(pattern) > MAX_REGEX_LENGTH:
        return False
    # ``(?:...)`` is a plain grouping for shape purposes; keeping the ``?``
    # would otherwise reject benign non-capturing groups.
    simplified = pattern.replace("(?:", "(")
    # Reject quantified groups whose body is itself quantified, alternated or
    # optional: ``(a+)+``, ``(a|aa)+`` and ``(a?)+`` all backtrack
    # exponentially on a failing match.
    if re.search(r"\([^)]*[+*{|?][^)]*\)[+*{]", simplified):
        return False
    if re.search(r"(?:\.\*|\.\+)(?:\.\*|\.\+)", pattern):
        return False
    wildcards = re.findall(r"(?:\.\*|\.\+|\[[^\]]*\][+*]|\([^)]*\)[+*])", pattern)
    return len(wildcards) <= _MAX_UNBOUNDED_WILDCARDS


@lru_cache(maxsize=MAX_REGEX_CACHE)
def _compile_regex(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern[str] | None:
    """Compile lazily on first use; the cache keeps repeated matches cheap.

    Compiling thousands of list patterns up front dominated list-load time for
    no benefit: most rules never see a candidate request.
    """
    if not _regex_shape_ok(pattern):
        return None
    try:
        return re.compile(pattern, flags)
    except re.error:
        return None


@dataclass(frozen=True, slots=True)
class MatchResult:
    """Outcome of one request match, including which rule decided it."""

    blocked: bool
    source: str = "none"
    rule: str = ""

    def __bool__(self) -> bool:
        return self.blocked


@dataclass(frozen=True, slots=True)
class NetworkRule:
    """One parsed network filter rule."""

    pattern: str
    exception: bool = False
    host: str | None = None
    tail_source: str | None = None
    regex_source: str | None = None
    token: str = ""
    resource_types: frozenset[str] = frozenset()
    excluded_types: frozenset[str] = frozenset()
    third_party: bool | None = None
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    important: bool = False
    raw: str = ""

    @property
    def site_specific(self) -> bool:
        """True when a ``$domain=`` option binds the rule to listed pages.

        uBlock Origin's ``$genericblock`` disables rules that apply to every
        site (including hostname rules such as ``||ads.example^``); rules with
        a ``$domain=`` restriction stay active.
        """
        return bool(self.include_domains or self.exclude_domains)

    def matches(
        self,
        *,
        url: str,
        url_lower: str,
        host: str,
        after_host: str,
        page_host: str,
        resource_type: str,
        after_host_with_port: str = "",
        third_party_value: bool | None = None,
        page_candidates: tuple[str, ...] = (),
    ) -> bool:
        # The literal token is the cheapest and most selective test; run it
        # before option checks so a scan over thousands of generic rules stays
        # a substring check for almost every candidate request.
        if self.token and self.token not in url_lower:
            return False
        if self.resource_types and resource_type not in self.resource_types:
            return False
        if self.excluded_types and resource_type in self.excluded_types:
            return False
        if self.include_domains or self.exclude_domains:
            if not page_host:
                return False
            candidates = page_candidates or _host_candidates(page_host)
            if self.include_domains and not any(domain in candidates for domain in self.include_domains):
                return False
            if any(domain in candidates for domain in self.exclude_domains):
                return False
        if self.third_party is not None:
            third_party = third_party_value if third_party_value is not None else _is_third_party(host, page_host)
            if third_party is None or third_party != self.third_party:
                return False
        if self.host is not None:
            if host != self.host and not host.endswith("." + self.host):
                return False
            if self.tail_source is not None:
                tail_regex = _compile_regex(self.tail_source)
                if tail_regex is None:
                    return False
                if not (
                    tail_regex.match(after_host) or (after_host_with_port and tail_regex.match(after_host_with_port))
                ):
                    return False
            return True
        if self.regex_source is not None:
            regex = _compile_regex(self.regex_source)
            return regex is not None and regex.search(url) is not None
        return False


@dataclass(frozen=True, slots=True)
class _GenericRuleIndex:
    """Token-prefix bucket index for generic network rules.

    Every rule's ``token`` is a literal substring any matching URL must
    contain. Rules with a token of at least ``_GENERIC_TOKEN_PREFIX_LEN``
    characters are bucketed by the token's leading N characters, so a lookup
    only tests rules whose bucket prefix occurs in the URL. Rules with no
    usable token stay in ``short`` and are always scanned. This keeps matching
    complete filter lists fast without changing rule semantics.
    """

    buckets: dict[str, tuple[NetworkRule, ...]]
    short: tuple[NetworkRule, ...]

    @classmethod
    def build(cls, rules: Iterable[NetworkRule]) -> _GenericRuleIndex:
        buckets: dict[str, list[NetworkRule]] = {}
        short: list[NetworkRule] = []
        for rule in rules:
            token = rule.token
            if len(token) >= _GENERIC_TOKEN_PREFIX_LEN:
                buckets.setdefault(token[:_GENERIC_TOKEN_PREFIX_LEN], []).append(rule)
            else:
                short.append(rule)
        return cls(
            buckets={key: tuple(value) for key, value in buckets.items()},
            short=tuple(short),
        )

    def candidates(self, url_lower: str) -> Iterable[NetworkRule]:
        if self.buckets and len(url_lower) >= _GENERIC_TOKEN_PREFIX_LEN:
            seen: set[str] = set()
            width = _GENERIC_TOKEN_PREFIX_LEN
            for index in range(len(url_lower) - width + 1):
                gram = url_lower[index : index + width]
                if gram in seen:
                    continue
                seen.add(gram)
                bucket = self.buckets.get(gram)
                if bucket:
                    yield from bucket
        yield from self.short


@dataclass(frozen=True, slots=True)
class CosmeticRule:
    selector: str
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    exception: bool = False

    def applies_to(self, host: str, candidates: tuple[str, ...]) -> bool:
        if self.include_domains and not any(domain in candidates for domain in self.include_domains):
            return False
        if any(domain in candidates for domain in self.exclude_domains):
            return False
        return True


@dataclass(frozen=True, slots=True)
class CosmeticExemptRule:
    """An exception rule that disables cosmetic hiding for matching sites.

    ``@@||site^$generichide`` (ABP) / ``$ghide`` (uBO) suppresses generic
    cosmetic selectors, ``$elemhide`` / ``$ehide`` suppresses all cosmetic
    hiding, ``$specifichide`` / ``$shide`` suppresses only domain-specific
    selectors, and ``$genericblock`` disables generic network rules for pages
    on the site (host-specific block rules still apply). Cosmetic switches
    never change network request blocking.
    """

    host: str | None = None
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    generichide: bool = False
    elemhide: bool = False
    specifichide: bool = False
    genericblock: bool = False
    raw: str = ""

    def applies_to(self, candidates: tuple[str, ...]) -> bool:
        # ``candidates`` is already the label-boundary suffix chain (and a
        # single element for IP literals), so membership is the exact test.
        if self.host is not None and self.host not in candidates:
            return False
        if self.include_domains and not any(domain in candidates for domain in self.include_domains):
            return False
        if any(domain in candidates for domain in self.exclude_domains):
            return False
        return True


@dataclass(frozen=True, slots=True)
class _BundledSnapshot:
    hosts: frozenset[str]
    generic: tuple[CosmeticRule, ...]
    domain: dict[str, tuple[CosmeticRule, ...]]
    exceptions: tuple[CosmeticRule, ...]


def _bundled_resource_bytes(name: str) -> bytes | None:
    try:
        return resources.files("weblens").joinpath(*_BUNDLED_DIR, name).read_bytes()
    except (OSError, ModuleNotFoundError, ValueError):
        return None


def _bundled_text(name: str) -> str:
    data = _bundled_resource_bytes(name)
    if not data:
        return ""
    try:
        return gzip.decompress(data).decode("utf-8", errors="replace")
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        return ""


def bundled_snapshot() -> dict[str, Any]:
    """Metadata of the bundled EasyList/EasyPrivacy-derived snapshot.

    Returns an empty dict when the snapshot data is unavailable.
    """
    data = _bundled_resource_bytes(_BUNDLED_SNAPSHOT)
    if not data:
        return {}
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@lru_cache(maxsize=1)
def _bundled_snapshot() -> _BundledSnapshot:
    """Parse the bundled snapshot once per process."""
    hosts = frozenset(
        host
        for line in _bundled_text(_BUNDLED_HOSTS).splitlines()
        if line and not line.startswith("!") and (host := normalize_domain(line)) is not None
    )
    parser = AdBlocker()
    parser._load_filter_text(_bundled_text(_BUNDLED_COSMETIC_GENERIC))
    parser._load_filter_text(_bundled_text(_BUNDLED_COSMETIC_DOMAIN))
    domain: dict[str, tuple[CosmeticRule, ...]] = {
        key: tuple(rules) for key, rules in parser._cosmetic_domain_rules.items()
    }
    return _BundledSnapshot(
        hosts=hosts,
        generic=tuple(parser._cosmetic_generic_rules),
        domain=domain,
        exceptions=tuple(parser._cosmetic_exception_rules),
    )


_COSMETIC_INIT_TEMPLATE = """
(() => {
  const skipRules = __WEBLENS_SKIP_RULES__;
  if (skipRules && skipRules.length) {
    const rawHost = String((typeof location !== 'undefined' && location.hostname) || '').toLowerCase();
    const hostname = rawHost.replace(/\\.$/, '');
    const matches = (domain) => hostname === domain || hostname.endsWith('.' + domain);
    for (const rule of skipRules) {
      if (rule.host && !matches(rule.host)) continue;
      const include = rule.include || [];
      if (include.length && !include.some(matches)) continue;
      const exclude = rule.exclude || [];
      if (exclude.length && exclude.some(matches)) continue;
      return;
    }
  }
  const css = __WEBLENS_CSS__;
  const id = __WEBLENS_STYLE_ID__;
  try {
    const KEY = '__weblensCosmetic';
    const state = window[KEY] || (window[KEY] = {
      sheets: {}, order: [], parsed: {}, modes: {}, adopted: {},
      timer: 0, observer: null
    });
    if (!Object.prototype.hasOwnProperty.call(state.sheets, id)) state.order.push(id);
    if (state.sheets[id] !== css) {
      state.sheets[id] = css;
      delete state.parsed[id];
    }

    const rulesFor = (text) => {
      const hide = [];
      const revert = [];
      for (const line of String(text || '').split('\\n')) {
        const cut = line.lastIndexOf('{');
        if (cut <= 0) continue;
        const selector = line.slice(0, cut).trim();
        if (!selector) continue;
        const body = line.slice(cut + 1);
        if (body.indexOf('display:none') !== -1) hide.push(selector);
        else if (body.indexOf('display:revert') !== -1) revert.push(selector);
      }
      return { hide: hide, revert: revert };
    };

    const eachMatch = (selector, fn) => {
      try {
        const nodes = document.querySelectorAll(selector);
        for (const el of nodes) fn(el);
      } catch (e) {}
    };

    const applyList = (selectors, fn) => {
      // :is() is forgiving: one unsupported selector does not discard a whole
      // chunk, and thousands of selectors become a handful of DOM queries.
      for (let i = 0; i < selectors.length; i += 100) {
        const chunk = selectors.slice(i, i + 100);
        let matched = false;
        try {
          const nodes = document.querySelectorAll(':is(' + chunk.join(',') + ')');
          for (const el of nodes) fn(el);
          matched = true;
        } catch (e) {}
        if (!matched) { for (const selector of chunk) eachMatch(selector, fn); }
      }
    };

    const applyInline = () => {
      for (const sheetId of state.order) {
        const parsed = state.parsed[sheetId]
          || (state.parsed[sheetId] = rulesFor(state.sheets[sheetId]));
        applyList(parsed.hide, (el) => {
          el.style.setProperty('display', 'none', 'important');
        });
        applyList(parsed.revert, (el) => {
          el.style.removeProperty('display');
        });
      }
    };

    const watchInline = () => {
      try { applyInline(); } catch (e) {}
      if (state.observer || typeof MutationObserver === 'undefined') return;
      const root = document.documentElement || document;
      state.observer = new MutationObserver(() => {
        if (state.timer) return;
        state.timer = setTimeout(() => {
          state.timer = 0;
          try { applyInline(); } catch (e) {}
        }, 0);
      });
      state.observer.observe(root, { childList: true, subtree: true });
    };

    const add = () => {
      // 1) A normal <style> tag: cheapest, and CSS covers future DOM changes.
      try {
        let style = document.getElementById(id);
        if (!style) {
          style = document.createElement('style');
          style.id = id;
          (document.head || document.documentElement).appendChild(style);
        }
        style.textContent = css;
        let sheet = null;
        try { sheet = style.sheet; } catch (e) { sheet = null; }
        if (sheet) { state.modes[id] = 'style'; return; }
      } catch (e) {}

      // 2) A strict CSP leaves the <style> element without a stylesheet.
      // Constructed stylesheets are not governed by style-src and still apply
      // to nodes added later.
      try {
        if ('adoptedStyleSheets' in document && typeof CSSStyleSheet !== 'undefined') {
          let sheet = state.adopted[id];
          if (sheet) {
            sheet.replaceSync(css);
          } else {
            sheet = new CSSStyleSheet();
            sheet.replaceSync(css);
            document.adoptedStyleSheets = document.adoptedStyleSheets.concat([sheet]);
            state.adopted[id] = sheet;
          }
          state.modes[id] = 'adopted';
          return;
        }
      } catch (e) {}

      // 3) Last resort: hide matching nodes with inline styles and watch for
      // nodes inserted later. Only the same display rule is applied.
      state.modes[id] = 'inline';
      watchInline();
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', add, { once: true });
    } else {
      add();
    }
  } catch (e) {}
})();
"""


def cosmetic_init_script(
    css: str = COSMETIC_CSS,
    style_id: str = _STYLE_ID,
    *,
    skip_rules: Iterable[dict[str, Any]] = (),
) -> str:
    """Return an init script that injects or updates one cosmetic style sheet.

    Three delivery paths are attempted in order: a normal ``<style>`` element;
    a constructed stylesheet in ``document.adoptedStyleSheets`` when a strict
    Content-Security-Policy blocks inline styles; and finally per-element inline
    ``display:none`` with a MutationObserver for dynamically added nodes. Site
    sheets (registered under a separate id) are reapplied in registration order,
    so ``display:revert`` exceptions still win in every fallback path.

    ``skip_rules`` describes sites where the sheet must not be injected at all
    (``$generichide`` / ``$ghide`` / ``$elemhide`` exemptions from a filter
    list). Each rule is ``{"host": str, "include": [...], "exclude": [...]}``
    and is evaluated on label boundaries in the page's own JS context.
    """
    serialized: list[dict[str, Any]] = []
    for raw in skip_rules:
        if not isinstance(raw, dict):
            continue
        host = str(raw.get("host") or "").strip().lower()
        include = [str(item).strip().lower() for item in raw.get("include", ()) if str(item).strip()]
        exclude = [str(item).strip().lower() for item in raw.get("exclude", ()) if str(item).strip()]
        serialized.append({"host": host, "include": include, "exclude": exclude})
    return (
        _COSMETIC_INIT_TEMPLATE.replace("__WEBLENS_SKIP_RULES__", json.dumps(serialized))
        .replace("__WEBLENS_STYLE_ID__", json.dumps(style_id))
        .replace("__WEBLENS_CSS__", json.dumps(css))
    )


def site_cosmetic_script(css: str) -> str:
    """Script for domain-specific cosmetic CSS (evaluated after navigation)."""
    return cosmetic_init_script(css, style_id=_SITE_STYLE_ID)


def strip_cosmetic_styles(html: str) -> str:
    """Remove WebLens' own injected cosmetic ``<style>`` elements from HTML.

    The Chromium and DevTools engines add the ad-blocking stylesheet to every
    document as ``<style id="weblens-adblock-style">`` (plus an optional
    per-site sheet). With the bundled filter snapshot that stylesheet is
    hundreds of kilobytes and says nothing about the page: left in the HTML
    the read views parse, it pushes the real document past their input bound
    and hides every link, table, form and heading. It is also noise the caller
    never asked for, so ``html`` returns the page without it.
    """
    if not html or "weblens-adblock" not in html:
        return html
    return _COSMETIC_STYLE_RE.sub("", html)


class AdBlocker:
    """Host suffix filter, ABP-style network rules and cosmetic selectors."""

    def __init__(
        self,
        blocked: Iterable[str] = (),
        allowed: Iterable[str] = (),
        *,
        filter_lists: Iterable[str] | str = (),
        filter_list_paths: Iterable[str] | str = (),
        bundled_lists: bool = False,
    ) -> None:
        self.warnings: list[str] = []
        self.stats: dict[str, int] = {"checked": 0, "blocked": 0, "allowed": 0}
        self._explicit_blocked = frozenset(d for d in (normalize_domain(x) for x in blocked) if d)
        self.allowed = frozenset(d for d in (normalize_domain(x) for x in allowed) if d)

        self._filter_host_blocks: set[str] = set()
        self._block_host_rules: dict[str, list[NetworkRule]] = {}
        self._block_generic_rules: list[NetworkRule] = []
        self._block_generic_index: _GenericRuleIndex | None = None
        self._block_regex_rules: list[NetworkRule] = []
        self._exception_host_rules: dict[str, list[NetworkRule]] = {}
        self._exception_generic_rules: list[NetworkRule] = []
        self._exception_generic_index: _GenericRuleIndex | None = None
        self._exception_regex_rules: list[NetworkRule] = []

        self._cosmetic_generic_rules: list[CosmeticRule] = []
        # ``~domain##selector`` rules: generic everywhere except listed sites,
        # so they are applied per host in ``cosmetic_css_for`` rather than in
        # the global stylesheet.
        self._cosmetic_generic_excluded_rules: list[CosmeticRule] = []
        self._cosmetic_domain_rules: dict[str, list[CosmeticRule]] = {}
        self._cosmetic_exception_rules: list[CosmeticRule] = []
        # ``$generichide`` / ``$ghide`` / ``$elemhide`` / ``$ehide`` /
        # ``$specifichide`` / ``$shide`` exception rules: site-scoped switches
        # that turn cosmetic sheets off without changing network blocking.
        self._cosmetic_exempt_rules: list[CosmeticExemptRule] = []
        self._cosmetic_cache: dict[str, str] = {}
        self._cosmetic_exempt_cache: dict[str, dict[str, bool]] = {}
        self._generic_block_cache: dict[str, bool] = {}
        self._generic_cosmetic_cache: str | None = None
        self._filter_generic_cosmetic_count = 0
        self._filter_domain_cosmetic_count = 0
        self._filter_cosmetic_exception_count = 0
        self._filter_generic_rule_count = 0
        self._filter_regex_rule_count = 0
        self._filter_exception_rule_count = 0
        self._warned_exception_rules = False
        self._warned_generic = False
        self._warned_domain = False
        self._warned_generic_network = False
        self._warned_regex = False
        self._warned_host_rules = False
        self._warned_cosmetic_exceptions = False
        self._warned_truncated = False

        self._bundled: _BundledSnapshot | None = _bundled_snapshot() if bundled_lists else None
        if bundled_lists and self._bundled is not None and not self._bundled.hosts and not self._bundled.generic:
            self._warn("bundled adblock snapshot unavailable or empty; built-in list only")
        self._bundled_hosts: frozenset[str] = self._bundled.hosts if self._bundled is not None else frozenset()
        self._badfilter_signatures: set[str] = set()

        # A bare string is one list, not an iterable of one-character lists.
        if isinstance(filter_lists, str):
            filter_lists = (filter_lists,)
        if isinstance(filter_list_paths, str):
            filter_list_paths = (filter_list_paths,)
        filter_texts: list[str] = [text for text in filter_lists if text]
        for raw_path in filter_list_paths:
            content = self._read_filter_list(str(raw_path))
            if content is not None:
                filter_texts.append(content)
        # ``$badfilter`` can appear before or after the rule it disables, so
        # collect every badfilter signature across all loaded lists first and
        # then parse the lists with matching rules suppressed.
        for text in filter_texts:
            self._collect_badfilter_signatures(text)
        for text in filter_texts:
            self._load_filter_text(text)
        self._block_generic_index = _GenericRuleIndex.build(self._block_generic_rules)
        self._exception_generic_index = _GenericRuleIndex.build(self._exception_generic_rules)

        self.blocked = frozenset(self._explicit_blocked | self._filter_host_blocks)
        self.filter_list_rules = (
            self._filter_host_rule_count()
            + self._filter_generic_rule_count
            + self._filter_regex_rule_count
            + self._filter_exception_rule_count
        )

    @classmethod
    def from_settings(cls, settings: Any) -> AdBlocker:
        """Build a blocker from the browser adblock settings fields."""
        extra = parse_domain_list(str(getattr(settings, "browser_adblock_extra_domains", "") or ""))
        allowed = parse_domain_list(str(getattr(settings, "browser_adblock_allow_domains", "") or ""))
        paths = parse_filter_list_paths(str(getattr(settings, "browser_adblock_filter_lists", "") or ""))
        bundled = bool(getattr(settings, "browser_adblock_bundled_lists", True))
        return cls(
            (*DEFAULT_BLOCKED_DOMAINS, *extra),
            allowed,
            filter_list_paths=paths,
            bundled_lists=bundled,
        )

    @property
    def bundled_host_count(self) -> int:
        return len(self._bundled_hosts)

    def _read_filter_list(self, raw_path: str) -> str | None:
        path = Path(raw_path).expanduser()
        try:
            if not path.is_file():
                self._warn(f"filter list not found: {raw_path}")
                return None
            if path.stat().st_size > MAX_FILTER_LIST_BYTES:
                self._warn(f"filter list exceeds size limit: {raw_path}")
                return None
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._warn(f"filter list unreadable: {raw_path}: {exc}")
            return None

    def _warn(self, message: str) -> None:
        if len(self.warnings) < 20:
            self.warnings.append(message)

    @staticmethod
    def _rule_signature(line: str, *, drop_badfilter: bool = False) -> str:
        """Canonical identity of one network rule for ``$badfilter`` matching.

        Option order is irrelevant in ABP/uBO, so options are lowercased and
        sorted. The pattern itself is kept verbatim because URL paths can be
        case-sensitive; the ``@@`` prefix is part of the identity so a
        badfilter cannot accidentally remove a rule of the opposite polarity.
        """
        exception = line.startswith("@@")
        body = line[2:] if exception else line
        pattern, options = _split_pattern_options(body.strip())
        if not pattern:
            return ""
        tokens: list[str] = []
        for raw_option in options.split(","):
            option = raw_option.strip().lower()
            if not option:
                continue
            if drop_badfilter and option == "badfilter":
                continue
            tokens.append(option)
        tokens.sort()
        return ("@@" if exception else "") + pattern + "$" + ",".join(tokens)

    @classmethod
    def _badfilter_signature(cls, line: str) -> str:
        exception = line.startswith("@@")
        body = line[2:] if exception else line
        _, options = _split_pattern_options(body.strip())
        if not options:
            return ""
        tokens = [option.strip().lower() for option in options.split(",") if option.strip()]
        if "badfilter" not in tokens:
            return ""
        return cls._rule_signature(line, drop_badfilter=True)

    def _collect_badfilter_signatures(self, text: str) -> None:
        count = 0
        for raw_line in text.splitlines():
            count += 1
            if count > MAX_FILTER_LINES:
                break
            line = raw_line.strip().lstrip("\ufeff").strip()
            if not line or line.startswith("!") or line.startswith("[") or line.startswith("#"):
                continue
            if "##" in line or "#@#" in line or "#?#" in line or "#$#" in line or "#%#" in line:
                continue
            signature = self._badfilter_signature(line)
            if signature:
                self._badfilter_signatures.add(signature)

    def _filter_host_rule_count(self) -> int:
        return sum(len(rules) for rules in self._block_host_rules.values()) + sum(
            len(rules) for rules in self._exception_host_rules.values()
        )

    def _network_pools_full(self, exception: bool) -> bool:
        # Only skip once the corresponding limit warning has already been
        # emitted, so the first discarded rule still reports the limit.
        if exception:
            return self._filter_exception_rule_count >= MAX_EXCEPTION_RULES and self._warned_exception_rules
        return (
            self._filter_generic_rule_count >= MAX_GENERIC_RULES
            and self._filter_regex_rule_count >= MAX_REGEX_RULES
            and self._warned_generic_network
            and self._warned_regex
        )

    def _load_filter_text(self, text: str) -> None:
        if not text:
            return
        count = 0
        for raw_line in text.splitlines():
            count += 1
            if count > MAX_FILTER_LINES:
                if not self._warned_truncated:
                    self.warnings.append("filter list line limit reached; remaining lines ignored")
                    self._warned_truncated = True
                break
            line = raw_line.strip().lstrip("\ufeff").strip()
            if not line or line.startswith("!") or line.startswith("["):
                continue
            if "##" in line or "#@#" in line or "#?#" in line or "#$#" in line or "#%#" in line:
                self._parse_cosmetic_line(line)
                continue
            if line.startswith("#"):
                continue
            exception = line.startswith("@@")
            if exception and self._parse_cosmetic_exempt_line(line):
                continue
            pattern = line[2:] if exception else line
            # Host rules stay eligible (they are cheap set lookups and capped
            # per host), but once the generic/regex/exception pools are full
            # skip parsing further non-host lines instead of paying the regex
            # translation cost only to discard them.
            if not pattern.startswith("||") and self._network_pools_full(exception):
                continue
            rule = self._parse_network_rule(pattern, exception, raw=line)
            if rule is not None:
                self._add_network_rule(rule)

    def _parse_cosmetic_exempt_line(self, line: str) -> bool:
        """Parse a site-switch exception; return True when consumed.

        Only ``@@`` rules whose options are cosmetic switches or
        ``$genericblock`` (optionally with the resource-type/party options uBO
        emits alongside them) and whose pattern is ``*`` or a host-only
        ``||host^`` are accepted. Anything else returns False so the normal
        network parser handles or skips the line.
        """
        if not line.startswith("@@"):
            return False
        pattern, options = _split_pattern_options(line[2:].strip())
        if not options:
            return False
        generichide = elemhide = specifichide = genericblock = False
        include_domains: list[str] = []
        exclude_domains: list[str] = []
        for raw_option in options.split(","):
            option = raw_option.strip()
            if not option:
                continue
            lowered = option.lower()
            negated = lowered.startswith("~")
            key = lowered[1:] if negated else lowered
            if "=" in key:
                option_name, option_value = key.split("=", 1)
                if option_name == "domain" and not negated:
                    for raw_domain in option_value.split("|"):
                        domain_negated = raw_domain.startswith("~")
                        domain = normalize_domain(raw_domain[1:] if domain_negated else raw_domain)
                        if domain is not None:
                            (exclude_domains if domain_negated else include_domains).append(domain)
                    continue
                return False
            if negated:
                return False
            if key in {"generichide", "ghide"}:
                generichide = True
            elif key in {"elemhide", "ehide"}:
                elemhide = True
            elif key in {"specifichide", "shide"}:
                specifichide = True
            elif key == "genericblock":
                genericblock = True
            elif (
                key == "all"
                or key in _TYPE_OPTION_MAP
                or key in {"third-party", "3p", "first-party", "1p", "important"}
            ):
                # uBO emits ``@@*$ghide,xhr,domain=...``; the type option does
                # not change the site-switch decision, so it is ignored here.
                continue
            else:
                return False
        if not (generichide or elemhide or specifichide or genericblock):
            return False
        host: str | None
        if pattern in {"*", ""}:
            host = None
        elif pattern.startswith("||"):
            rest = pattern[2:]
            if rest.endswith("^"):
                rest = rest[:-1]
            if not rest or any(char in rest for char in "*/^|"):
                return False
            host = normalize_domain(rest)
            if host is None:
                return False
        else:
            return False
        if len(self._cosmetic_exempt_rules) >= MAX_COSMETIC_EXCEPTIONS:
            if not self._warned_cosmetic_exceptions:
                self.warnings.append("cosmetic exception limit reached; remaining ignored")
                self._warned_cosmetic_exceptions = True
            return True
        self._cosmetic_exempt_rules.append(
            CosmeticExemptRule(
                host=host,
                include_domains=tuple(dict.fromkeys(include_domains)),
                exclude_domains=tuple(dict.fromkeys(exclude_domains)),
                generichide=generichide,
                elemhide=elemhide,
                specifichide=specifichide,
                genericblock=genericblock,
                raw=line,
            )
        )
        return True

    def _parse_network_rule(self, line: str, exception: bool, *, raw: str = "") -> NetworkRule | None:
        pattern, options = _split_pattern_options(line.strip())
        if not pattern:
            return None
        resource_types: set[str] = set()
        excluded_types: set[str] = set()
        third_party: bool | None = None
        include_domains: list[str] = []
        exclude_domains: list[str] = []
        important = False
        if options:
            for raw_option in options.split(","):
                option = raw_option.strip()
                if not option:
                    continue
                lowered = option.lower()
                negated = lowered.startswith("~")
                key = lowered[1:] if negated else lowered
                if "=" in key:
                    option_name, option_value = key.split("=", 1)
                    if option_name == "domain" and not negated:
                        for raw_domain in option_value.split("|"):
                            domain_negated = raw_domain.startswith("~")
                            domain = normalize_domain(raw_domain[1:] if domain_negated else raw_domain)
                            if domain is None:
                                continue
                            (exclude_domains if domain_negated else include_domains).append(domain)
                        continue
                    if option_name in {"redirect", "rewrite"} and not negated:
                        # A block rule with ``$redirect=noop.js`` (uBO) or
                        # ``$rewrite=abp-resource:...`` (ABP) is meant to
                        # replace the ad resource with a harmless stub. We do
                        # not ship third-party stub resources, so aborting the
                        # request is the strict equivalent. Redirecting
                        # *exceptions* change semantics and are still skipped.
                        if exception:
                            return None
                        continue
                    # Other valued options (csp, removeparam, replace, to,
                    # from, denyallow, method, ...) change semantics; skip the
                    # rule rather than over-block.
                    return None
                if key in {"third-party", "3p"}:
                    third_party = not negated
                elif key in {"first-party", "1p"}:
                    third_party = negated
                elif key == "all":
                    target = excluded_types if negated else resource_types
                    target.update(_ALL_RESOURCE_TYPES)
                elif key in _TYPE_OPTION_MAP:
                    target = resource_types if not negated else excluded_types
                    target.update(_TYPE_OPTION_MAP[key])
                elif key == "important":
                    if negated:
                        return None
                    important = True
                else:
                    # Unknown options change matching semantics; skip the rule
                    # rather than risk over-blocking unrelated content.
                    return None

        common: dict[str, Any] = {
            "pattern": pattern,
            "exception": exception,
            "resource_types": frozenset(resource_types),
            "excluded_types": frozenset(excluded_types),
            "third_party": third_party,
            "include_domains": tuple(dict.fromkeys(include_domains)),
            "exclude_domains": tuple(dict.fromkeys(exclude_domains)),
            "important": important,
            "raw": raw,
        }

        if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
            source = pattern[1:-1]
            if not _regex_shape_ok(source):
                return None
            return NetworkRule(**common, regex_source=source, token=_regex_required_token(source))

        if pattern.startswith("||"):
            rest = pattern[2:]
            match = re.match(r"([A-Za-z0-9._-]+)(.*)", rest)
            if match is None:
                return None
            host = normalize_domain(match.group(1))
            if host is None:
                return None
            tail = match.group(2)
            tail_source = None
            token = ""
            if tail and tail != "^":
                tail_source = _translate_adblock_pattern(tail)
                if not _regex_shape_ok(tail_source):
                    return None
                token = _required_token(tail)
            return NetworkRule(**common, host=host, tail_source=tail_source, token=token)

        if len(pattern) < 2 or set(pattern) <= {"*", "^", "|"}:
            return None
        work = pattern
        prefix = ""
        suffix = ""
        if work.startswith("|"):
            work = work[1:]
            prefix = "^"
        if work.endswith("|"):
            work = work[:-1]
            suffix = "$"
        source = prefix + _translate_adblock_pattern(work) + suffix
        if not _regex_shape_ok(source):
            return None
        return NetworkRule(**common, regex_source=source, token=_required_token(work))

    def _add_network_rule(self, rule: NetworkRule) -> None:
        if self._badfilter_signatures and rule.raw:
            if self._rule_signature(rule.raw) in self._badfilter_signatures:
                return
        if rule.host is not None:
            unconditional_block = (
                not rule.exception
                and rule.tail_source is None
                and not rule.important
                and not rule.resource_types
                and not rule.excluded_types
                and rule.third_party is None
                and not rule.include_domains
                and not rule.exclude_domains
            )
            if unconditional_block:
                # O(1) host-set flag; accepted even if the per-host rule list
                # is already at its cap so `||host^` keeps working.
                self._filter_host_blocks.add(rule.host)
            table = self._exception_host_rules if rule.exception else self._block_host_rules
            bucket = table.get(rule.host)
            if bucket is not None and len(bucket) >= MAX_RULES_PER_HOST:
                if not self._warned_host_rules:
                    self.warnings.append("filter host rule limit reached; remaining ignored")
                    self._warned_host_rules = True
                return
            table.setdefault(rule.host, []).append(rule)
            return
        if rule.regex_source is None:
            return
        is_regex_rule = len(rule.pattern) > 2 and rule.pattern.startswith("/") and rule.pattern.endswith("/")
        if rule.exception:
            # Generic exception rules are scanned linearly like block rules,
            # so cap them too: a third-party list must not be able to make
            # every request scan an unbounded number of regexes.
            if self._filter_exception_rule_count >= MAX_EXCEPTION_RULES:
                if not self._warned_exception_rules:
                    self.warnings.append("filter exception rule limit reached; remaining ignored")
                    self._warned_exception_rules = True
                return
            self._filter_exception_rule_count += 1
            if is_regex_rule:
                self._exception_regex_rules.append(rule)
            else:
                self._exception_generic_rules.append(rule)
            return
        if is_regex_rule:
            if self._filter_regex_rule_count >= MAX_REGEX_RULES:
                if not self._warned_regex:
                    self.warnings.append("filter regex rule limit reached; remaining ignored")
                    self._warned_regex = True
                return
            self._filter_regex_rule_count += 1
            self._block_regex_rules.append(rule)
            return
        if self._filter_generic_rule_count >= MAX_GENERIC_RULES:
            if not self._warned_generic_network:
                self.warnings.append("filter generic rule limit reached; remaining ignored")
                self._warned_generic_network = True
            return
        self._filter_generic_rule_count += 1
        self._block_generic_rules.append(rule)

    def _parse_cosmetic_line(self, line: str) -> None:
        exception = "#@#" in line
        separator = "#@#" if exception else "##"
        if separator not in line:
            return
        domain_part, selector_part = line.split(separator, 1)
        selector = _valid_selector(selector_part)
        if selector is None:
            return
        include_domains: list[str] = []
        exclude_domains: list[str] = []
        for raw_domain in domain_part.split(","):
            raw_domain = raw_domain.strip()
            if not raw_domain:
                continue
            negated = raw_domain.startswith("~")
            domain = normalize_domain(raw_domain[1:] if negated else raw_domain)
            if domain is None:
                continue
            (exclude_domains if negated else include_domains).append(domain)
        include_tuple = tuple(dict.fromkeys(include_domains))
        exclude_tuple = tuple(dict.fromkeys(exclude_domains))
        rule = CosmeticRule(
            selector=selector,
            include_domains=include_tuple,
            exclude_domains=exclude_tuple,
            exception=exception,
        )
        if exception:
            if self._filter_cosmetic_exception_count >= MAX_COSMETIC_EXCEPTIONS:
                if not self._warned_cosmetic_exceptions:
                    self.warnings.append("cosmetic exception limit reached; remaining ignored")
                    self._warned_cosmetic_exceptions = True
                return
            self._filter_cosmetic_exception_count += 1
            self._cosmetic_exception_rules.append(rule)
            return
        if not include_tuple:
            if self._filter_generic_cosmetic_count >= MAX_GENERIC_COSMETIC:
                if not self._warned_generic:
                    self.warnings.append("generic cosmetic selector limit reached; remaining ignored")
                    self._warned_generic = True
                return
            self._filter_generic_cosmetic_count += 1
            if exclude_tuple:
                self._cosmetic_generic_excluded_rules.append(rule)
            else:
                self._cosmetic_generic_rules.append(rule)
            return
        for domain in include_tuple:
            if self._filter_domain_cosmetic_count >= MAX_DOMAIN_COSMETIC:
                if not self._warned_domain:
                    self.warnings.append("domain cosmetic selector limit reached; remaining ignored")
                    self._warned_domain = True
                return
            self._filter_domain_cosmetic_count += 1
            self._cosmetic_domain_rules.setdefault(domain, []).append(rule)

    @staticmethod
    def _matched_domain(host: str, domains: Set[str]) -> str:
        """Return the matching domain suffix on label boundaries, else ``""``."""
        if host in domains:
            return host
        for candidate in _host_candidates(host):
            if candidate in domains:
                return candidate
        return ""

    @staticmethod
    def _matches(host: str, domains: frozenset[str]) -> bool:
        """Match a host against a domain set on label boundaries."""
        return bool(AdBlocker._matched_domain(host, domains))

    def _first_match(
        self,
        host_rules: dict[str, list[NetworkRule]],
        generic_rules: _GenericRuleIndex | list[NetworkRule],
        regex_rules: list[NetworkRule],
        *,
        important_only: bool = False,
        include_generic: bool = True,
        **kwargs: Any,
    ) -> NetworkRule | None:
        url_lower = kwargs["url_lower"]
        for candidate in _host_candidates(kwargs["host"]):
            for rule in host_rules.get(candidate, ()):
                if important_only and not rule.important:
                    continue
                if not include_generic and not rule.site_specific:
                    continue
                if rule.token and rule.token not in url_lower:
                    continue
                if rule.matches(**kwargs):
                    return rule
        if not include_generic:
            return None
        candidates: Iterable[NetworkRule] = (
            generic_rules.candidates(url_lower)
            if isinstance(generic_rules, _GenericRuleIndex)
            else generic_rules
        )
        for rule in candidates:
            if important_only and not rule.important:
                continue
            if rule.token and rule.token not in url_lower:
                continue
            if rule.matches(**kwargs):
                return rule
        for rule in regex_rules:
            if important_only and not rule.important:
                continue
            if rule.token and rule.token not in url_lower:
                continue
            if rule.matches(**kwargs):
                return rule
        return None

    def blocks_host(self, host: str) -> bool:
        """True when the bare host is blocked as ``https://host/`` would be.

        Uses the same rule precedence as :meth:`match_url` — allow list, then
        exceptions, then host/bundled/filter rules — without touching request
        counters.
        """
        candidate = _normalize_url_host(host)
        if not candidate:
            return False
        return self._match_url(f"https://{candidate}/", resource_type="other", page_url="").blocked

    def match_url(
        self,
        url: str,
        *,
        resource_type: str = "other",
        page_url: str = "",
    ) -> MatchResult:
        """Match an http(s) request URL and report which rule decided it.

        ``page_url`` supplies the document origin for third-party and
        ``$domain=`` options. Without it, rules carrying those options do not
        match; plain host rules still do.

        Precedence: the configured allow list always wins; an ``$important``
        exception wins; a non-important ``@@`` exception cancels ordinary
        blocks (including the built-in/bundled host lists) but not an
        ``$important`` block rule.
        """
        result = self._match_url(url, resource_type=resource_type, page_url=page_url)
        self.stats["checked"] += 1
        self.stats["blocked" if result.blocked else "allowed"] += 1
        return result

    def _match_url(self, url: str, *, resource_type: str, page_url: str) -> MatchResult:
        try:
            parts = urlsplit(url)
        except ValueError:
            return MatchResult(False, "none", "")
        if parts.scheme not in {"http", "https"}:
            return MatchResult(False, "none", "")
        host = _normalize_url_host(str(parts.hostname or ""))
        if not host:
            return MatchResult(False, "none", "")
        allowed_domain = self._matched_domain(host, self.allowed)
        if allowed_domain:
            return MatchResult(False, "allow", allowed_domain)

        page_host = ""
        if page_url:
            try:
                page_host = _normalize_url_host(str(urlsplit(page_url).hostname or ""))
            except ValueError:
                page_host = ""

        host_port = parts.netloc.rsplit("@", 1)[-1]
        host_start = host_port.lower().find(host)
        after_host = parts.path
        after_host_with_port = parts.path if host_start == -1 else host_port[host_start + len(host) :] + parts.path
        if parts.query:
            after_host += "?" + parts.query
            after_host_with_port += "?" + parts.query
        if parts.fragment:
            after_host += "#" + parts.fragment
            after_host_with_port += "#" + parts.fragment

        rtype = str(resource_type or "other").lower()
        keyword_args: dict[str, Any] = {
            "url": url,
            "url_lower": url.lower(),
            "host": host,
            "after_host": after_host,
            "page_host": page_host,
            "resource_type": rtype,
            "after_host_with_port": after_host_with_port,
            "third_party_value": _is_third_party(host, page_host) if page_host else None,
            "page_candidates": _host_candidates(page_host) if page_host else (),
        }

        genericblock_disabled = bool(page_host) and self.generic_block_disabled(page_host)
        if rtype == "document" and self.generic_block_disabled(host):
            # The main-document request arrives before the page URL is
            # updated, so the target host decides its own $genericblock state.
            genericblock_disabled = True
        exc_host = self._first_match(
            self._exception_host_rules,
            self._exception_generic_index or self._exception_generic_rules,
            self._exception_regex_rules,
            **keyword_args,
        )
        if exc_host is not None:
            exc_important = exc_host if exc_host.important else None
            if exc_important is None:
                exc_important = self._first_match(
                    self._exception_host_rules,
                    self._exception_generic_index or self._exception_generic_rules,
                    self._exception_regex_rules,
                    important_only=True,
                    **keyword_args,
                )
            if exc_important is None:
                important_block = self._first_match(
                    self._block_host_rules,
                    self._block_generic_index or self._block_generic_rules,
                    self._block_regex_rules,
                    important_only=True,
                    include_generic=not genericblock_disabled,
                    **keyword_args,
                )
                if important_block is None:
                    return MatchResult(False, "exception", exc_host.raw or exc_host.pattern)
                return MatchResult(True, "important-rule", important_block.raw or important_block.pattern)
            return MatchResult(False, "exception", exc_important.raw or exc_important.pattern)

        blocked_domain = self._matched_domain(host, self._explicit_blocked)
        if blocked_domain:
            return MatchResult(True, "host", blocked_domain)
        if not genericblock_disabled:
            blocked_domain = self._matched_domain(host, self._filter_host_blocks)
            if blocked_domain:
                return MatchResult(True, "host", blocked_domain)
            if self._bundled_hosts:
                bundled_domain = self._matched_domain(host, self._bundled_hosts)
                if bundled_domain:
                    return MatchResult(True, "host", bundled_domain)
        rule = self._first_match(
            self._block_host_rules,
            self._block_generic_index or self._block_generic_rules,
            self._block_regex_rules,
            include_generic=not genericblock_disabled,
            **keyword_args,
        )
        if rule is not None:
            return MatchResult(
                True,
                "important-rule" if rule.important else "rule",
                rule.raw or rule.pattern,
            )
        return MatchResult(False, "none", "")

    def blocks_url(
        self,
        url: str,
        *,
        resource_type: str = "other",
        page_url: str = "",
    ) -> bool:
        """True when an http(s) request URL matches a block rule."""
        return self.match_url(url, resource_type=resource_type, page_url=page_url).blocked

    def _exception_selectors(self, host: str, candidates: tuple[str, ...]) -> set[str]:
        selectors = {rule.selector for rule in self._cosmetic_exception_rules if rule.applies_to(host, candidates)}
        if self._bundled is not None:
            selectors.update(rule.selector for rule in self._bundled.exceptions if rule.applies_to(host, candidates))
        return selectors

    def cosmetic_exemptions(self, host: str) -> dict[str, bool]:
        """Return ``$generichide`` / ``$elemhide`` / ``$specifichide`` state.

        These switches only control cosmetic hiding for the matching site and
        never affect network filtering.
        """
        result = {"generichide": False, "elemhide": False, "specifichide": False}
        candidate = _normalize_url_host(host)
        if not candidate:
            return result
        cached = self._cosmetic_exempt_cache.get(candidate)
        if cached is not None:
            return dict(cached)
        candidates = _host_candidates(candidate)
        for rule in self._cosmetic_exempt_rules:
            if not rule.applies_to(candidates):
                continue
            if rule.generichide:
                result["generichide"] = True
            if rule.elemhide:
                result["elemhide"] = True
            if rule.specifichide:
                result["specifichide"] = True
        if len(self._cosmetic_exempt_cache) >= MAX_COSMETIC_CACHE:
            self._cosmetic_exempt_cache.clear()
        self._cosmetic_exempt_cache[candidate] = result
        return dict(result)

    def generic_block_disabled(self, page_host: str) -> bool:
        """True when ``$genericblock`` disables generic network rules on a page."""
        candidate = _normalize_url_host(page_host)
        if not candidate:
            return False
        if not any(rule.genericblock for rule in self._cosmetic_exempt_rules):
            return False
        cached = self._generic_block_cache.get(candidate)
        if cached is not None:
            return cached
        candidates = _host_candidates(candidate)
        disabled = any(
            rule.genericblock and rule.applies_to(candidates)
            for rule in self._cosmetic_exempt_rules
        )
        if len(self._generic_block_cache) >= MAX_COSMETIC_CACHE:
            self._generic_block_cache.clear()
        self._generic_block_cache[candidate] = disabled
        return disabled

    def generic_cosmetic_skip_rules(self) -> list[dict[str, Any]]:
        """Site rules for which the generic cosmetic sheet must not be injected.

        Only ``$generichide`` / ``$ghide`` and ``$elemhide`` / ``$ehide`` affect
        the generic sheet; ``$specifichide`` is applied per site in
        :meth:`cosmetic_css_for` instead.
        """
        rules: list[dict[str, Any]] = []
        for rule in self._cosmetic_exempt_rules:
            if not (rule.generichide or rule.elemhide):
                continue
            rules.append(
                {
                    "host": rule.host or "",
                    "include": list(rule.include_domains),
                    "exclude": list(rule.exclude_domains),
                }
            )
        return rules

    def generic_cosmetic_css(self) -> str:
        """CSS from the built-in conservative selectors plus generic rules."""
        if self._generic_cosmetic_cache is not None:
            return self._generic_cosmetic_cache
        # Domain-scoped exceptions are applied per site in cosmetic_css_for so
        # a site exception never disables a generic selector everywhere.
        exile = {
            rule.selector
            for rule in self._cosmetic_exception_rules
            if not rule.include_domains and not rule.exclude_domains
        }
        if self._bundled is not None:
            exile.update(
                rule.selector
                for rule in self._bundled.exceptions
                if not rule.include_domains and not rule.exclude_domains
            )
        selectors: list[str] = []
        seen: set[str] = set()
        for rule in self._cosmetic_generic_rules:
            if rule.selector not in exile and rule.selector not in seen:
                seen.add(rule.selector)
                selectors.append(rule.selector)
        lines = [COSMETIC_CSS]
        lines.extend(f"{selector}{{display:none!important;}}" for selector in selectors)
        if self._bundled is not None:
            # Bundled selectors are trusted, already-sanitized CSS selector
            # lists. Group them so the injected stylesheet stays small (the
            # full EasyList generic set is ~13k selectors) while limiting the
            # blast radius of one selector the browser does not understand.
            bundled: list[str] = []
            for rule in self._bundled.generic:
                if rule.selector not in exile and rule.selector not in seen:
                    seen.add(rule.selector)
                    bundled.append(rule.selector)
            for index in range(0, len(bundled), 200):
                chunk = ",".join(bundled[index : index + 200])
                lines.append(f"{chunk}{{display:none!important;}}")
        self._generic_cosmetic_cache = "\n".join(lines)
        return self._generic_cosmetic_cache

    def cosmetic_css_for(self, host: str) -> str:
        """Domain-specific cosmetic CSS for ``host`` (empty when none applies).

        The returned CSS hides matched domain selectors and appends
        ``display:revert!important`` overrides for selectors rescued by a
        matching ``#@#`` exception rule. Because it is injected after the
        generic style element, the override wins for that site only.
        """
        candidate = _normalize_url_host(host)
        if not candidate:
            return ""
        cached = self._cosmetic_cache.get(candidate)
        if cached is not None:
            return cached
        candidates = _host_candidates(candidate)
        exemptions = self.cosmetic_exemptions(candidate)
        if exemptions["elemhide"]:
            if len(self._cosmetic_cache) >= MAX_COSMETIC_CACHE:
                self._cosmetic_cache.clear()
            self._cosmetic_cache[candidate] = ""
            return ""
        exile = self._exception_selectors(candidate, candidates)
        selectors: list[str] = []
        seen: set[str] = set()

        def _collect(rules: Iterable[CosmeticRule]) -> None:
            for rule in rules:
                if len(selectors) >= MAX_SELECTORS_PER_DOMAIN:
                    return
                if rule.selector in seen or rule.selector in exile:
                    continue
                if not rule.applies_to(candidate, candidates):
                    continue
                seen.add(rule.selector)
                selectors.append(rule.selector)

        if not exemptions["specifichide"]:
            for domain in candidates:
                _collect(self._cosmetic_domain_rules.get(domain, ()))
            if self._bundled is not None and len(selectors) < MAX_SELECTORS_PER_DOMAIN:
                for domain in candidates:
                    _collect(self._bundled.domain.get(domain, ()))
                    if len(selectors) >= MAX_SELECTORS_PER_DOMAIN:
                        break
        if not exemptions["generichide"] and len(selectors) < MAX_SELECTORS_PER_DOMAIN:
            _collect(self._cosmetic_generic_excluded_rules)
        lines = [f"{selector}{{display:none!important;}}" for selector in selectors]
        for selector in sorted(exile):
            if len(lines) >= MAX_SELECTORS_PER_DOMAIN * 2:
                break
            lines.append(f"{selector}{{display:revert!important;}}")
        css = "\n".join(lines)
        if len(self._cosmetic_cache) >= MAX_COSMETIC_CACHE:
            self._cosmetic_cache.clear()
        self._cosmetic_cache[candidate] = css
        return css


__all__ = [
    "COSMETIC_CSS",
    "DEFAULT_BLOCKED_DOMAINS",
    "AdBlocker",
    "CosmeticRule",
    "MatchResult",
    "NetworkRule",
    "bundled_snapshot",
    "cosmetic_init_script",
    "normalize_domain",
    "parse_domain_list",
    "parse_filter_list_paths",
    "site_cosmetic_script",
    "strip_cosmetic_styles",
]
