"""Browser engines behind one adapter protocol.

``BrowserEngine`` drives a real headless Chromium through a pinned loopback
egress proxy. ``FakeBrowserEngine`` implements the same protocol with an
in-memory page so the session runtime, approval lifecycle and budget accounting
can be tested without launching a browser.

The runtime never touches Playwright directly: it only sees
:class:`BrowserAdapter`. That is what makes the policy layer testable and what
keeps a missing Chromium from turning into an untested code path.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from html import unescape as _unescape_html
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from ..config import Settings
from ..errors import BrowserDomainBlocked, BrowserStaleElement
from ..net.browser_proxy import BrowserEgressProxy
from ..net.headers import HeaderRotator
from ..net.ssrf import DestinationPolicy
from .adblock import AdBlocker, cosmetic_init_script, site_cosmetic_script
from .extract import extract_from_html
from .redaction import redact_url

# --- action vocabulary ---------------------------------------------------------


class ActionKind(StrEnum):
    """Every action the runtime may dispatch. Anything else is rejected."""

    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    PRESS = "press"
    SUBMIT = "submit"
    SELECT = "select"
    SCROLL = "scroll"
    HOVER = "hover"
    WAIT = "wait"
    BACK = "back"
    FORWARD = "forward"
    RELOAD = "reload"
    READ = "read"
    EXTRACT = "extract"
    SCREENSHOT = "screenshot"
    CHECK = "check"
    EVALUATE = "evaluate"
    CLOSE = "close"


# Actions that cannot change remote state and therefore never need approval.
READ_ONLY_ACTIONS = frozenset(
    {
        ActionKind.NAVIGATE,
        ActionKind.SCROLL,
        ActionKind.HOVER,
        ActionKind.WAIT,
        ActionKind.BACK,
        ActionKind.FORWARD,
        ActionKind.RELOAD,
        ActionKind.READ,
        ActionKind.EXTRACT,
        ActionKind.SCREENSHOT,
    }
)

# Actions that always require an explicit approval, whatever the element is
# called. A keyword list can only catch the labels someone thought of; a
# button labelled "Continue" can still submit an order form, and a page is
# free to rename it tomorrow. The reviewed contract is therefore the stricter
# one: every click and every submit is approval-gated, and the label list is
# kept only to *classify* an action that is already gated.
ALWAYS_APPROVAL_ACTIONS = frozenset(
    {
        ActionKind.CLICK,
        ActionKind.SUBMIT,
        ActionKind.CHECK,
        ActionKind.EVALUATE,
    }
)

# Words in an accessible name or href that mark a click as consequential.
MUTATING_WORDS = frozenset(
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

_CHALLENGE_MARKERS = (
    "are you a robot",
    "verify you are human",
    "verify you are a human",
    "prove your humanity",
    "prove you are human",
    "prove you are not a robot",
    "confirm you are human",
    "confirm you are not a robot",
    "additional verification required",
    "checking your browser",
    "checking your browser before accessing",
    "checking if the site connection is secure",
    "cf-challenge",
    "cf-browser-verification",
    "challenge-platform",
    "challenge-running",
    "enable javascript and cookies",
    "unusual traffic",
    "just a moment...",
    "attention required! | cloudflare",
    "ddos protection by cloudflare",
    "complete the challenge",
    "complete the security check",
    "solve the challenge",
    "bot verification",
    "security verification required",
    "human verification",
    "js_challenge=1",
    "jsc_token=",
)

# Localised challenge-page phrases. Each is a sentence-level prompt, not a
# bare word like "captcha"/"security", and is only consulted for a page title
# or a short page, so a long article quoting the phrase is not flagged.
# Typographic apostrophes are normalised before matching.
_LOCALIZED_CHALLENGE_MARKERS = (
    # French
    "vérifiez que vous êtes humain",
    "vérifiez que vous êtes un humain",
    "veuillez vérifier que vous êtes humain",
    "vérifiez que vous n'êtes pas un robot",
    "nous vérifions votre navigateur",
    "vérification du navigateur",
    "vérification anti-robot",
    "vous devez confirmer que vous êtes humain",
    # German
    "bestätigen sie, dass sie ein mensch sind",
    "überprüfen sie, ob sie ein mensch sind",
    "überprüfen sie, dass sie kein roboter sind",
    "bitte bestätigen sie, dass sie kein roboter sind",
    "wir überprüfen ihren browser",
    "ihr browser wird überprüft",
    "browserüberprüfung",
    "überprüfung des browsers",
    "menschliche verifizierung",
    # Spanish
    "verifica que eres humano",
    "verifique que es humano",
    "verifica que no eres un robot",
    "verifique que no es un robot",
    "confirma que eres humano",
    "confirme que es humano",
    "estamos verificando tu navegador",
    "estamos comprobando su navegador",
    "comprobando tu navegador",
    "verificación del navegador",
    "verificación de seguridad requerida",
    "verificación humana",
    # Portuguese
    "verifique se você é humano",
    "verifique que você é humano",
    "confirme que você é humano",
    "confirme que você não é um robô",
    "verifique se você não é um robô",
    "estamos verificando seu navegador",
    "verificando seu navegador",
    "verificação do navegador",
    "verificação de segurança necessária",
    "verificação humana",
    # Italian
    "verifica di essere umano",
    "conferma di essere umano",
    "verificare di essere umano",
    "conferma di non essere un robot",
    "stiamo verificando il tuo browser",
    "verifica del browser",
    "controllo del browser",
    "verifica di sicurezza richiesta",
    "verifica umana",
    # Dutch
    "verifieer dat je een mens bent",
    "bevestig dat je een mens bent",
    "bevestig dat u een mens bent",
    "controleer of u een mens bent",
    "we controleren uw browser",
    "uw browser wordt gecontroleerd",
    "beveiligingscontrole vereist",
    "menselijke verificatie",
    # Polish
    "potwierdź, że jesteś człowiekiem",
    "sprawdź, czy jesteś człowiekiem",
    "potwierdź, że nie jesteś robotem",
    "sprawdzamy twoją przeglądarkę",
    "weryfikacja przeglądarki",
    "wymagana weryfikacja bezpieczeństwa",
    "weryfikacja człowieka",
    # Russian / Ukrainian
    "подтвердите, что вы человек",
    "проверьте, что вы человек",
    "подтвердите, что вы не робот",
    "проверьте, что вы не робот",
    "проверяем ваш браузер",
    "проверка браузера",
    "требуется проверка безопасности",
    "проверка на робота",
    "підтвердьте, що ви людина",
    "перевірте, що ви людина",
    "підтвердьте, що ви не робот",
    "перевіряємо ваш браузер",
    "перевірка браузера",
    "потрібна перевірка безпеки",
    # Japanese
    "人間であることを確認してください",
    "ロボットではないことを確認してください",
    "ブラウザを確認しています",
    "ブラウザの確認中です",
    "セキュリティチェックが必要です",
    "アクセスを続行するには確認してください",
    "人間確認",
    # Chinese (simplified and traditional)
    "请验证您是真人",
    "请确认您是人类",
    "请验证您不是机器人",
    "请确认您不是机器人",
    "请完成安全验证",
    "正在检查您的浏览器",
    "正在验证您的浏览器",
    "需要安全验证",
    "人机验证",
    "請驗證您是真人",
    "請確認您是人類",
    "請驗證您不是機器人",
    "請確認您不是機器人",
    "請完成安全驗證",
    "正在檢查您的瀏覽器",
    "需要安全驗證",
    "人機驗證",
    # Korean
    "사람인지 확인하세요",
    "사람임을 확인하세요",
    "로봇이 아님을 확인하세요",
    "브라우저를 확인하는 중입니다",
    "보안 확인이 필요합니다",
    "사람 확인",
    # Arabic
    "يرجى التحقق من أنك إنسان",
    "الرجاء التحقق من أنك إنسان",
    "يرجى تأكيد أنك لست روبوتًا",
    "تأكد من أنك لست روبوتًا",
    "جارٍ التحقق من متصفحك",
    "التحقق الأمني مطلوب",
    "تحقق من أنك إنسان",
    # Turkish
    "insan olduğunuzu doğrulayın",
    "insan olduğunuzu onaylayın",
    "robot olmadığınızı doğrulayın",
    "tarayıcınız kontrol ediliyor",
    "tarayıcınız denetleniyor",
    "güvenlik doğrulaması gerekli",
    # Indonesian
    "verifikasi bahwa anda adalah manusia",
    "pastikan anda adalah manusia",
    "pastikan anda bukan robot",
    "memeriksa browser anda",
    "pemeriksaan keamanan diperlukan",
    "verifikasi manusia",
    # Hindi
    "सत्यापित करें कि आप मानव हैं",
    "कृपया पुष्टि करें कि आप मानव हैं",
    "जांचें कि आप रोबोट नहीं हैं",
    "आपका ब्राउज़र जांचा जा रहा है",
    "सुरक्षा सत्यापन आवश्यक है",
    # Vietnamese
    "xác minh bạn là con người",
    "vui lòng xác minh bạn là con người",
    "xác minh rằng bạn không phải là robot",
    "đang kiểm tra trình duyệt của bạn",
    "cần xác minh bảo mật",
    # Thai
    "โปรดยืนยันว่าคุณเป็นมนุษย์",
    "ยืนยันว่าคุณเป็นมนุษย์",
    "ยืนยันว่าคุณไม่ใช่หุ่นยนต์",
    "กำลังตรวจสอบเบราว์เซอร์ของคุณ",
    "ต้องมีการตรวจสอบความปลอดภัย",
    # Nordic / Central European / Greek / Hebrew
    "verifiera att du är en människa",
    "bekräfta att du är en människa",
    "verifiera att du inte är en robot",
    "kontrollerar din webbläsare",
    "säkerhetskontroll krävs",
    "bekreft at du er et menneske",
    "bekreft at du ikke er en robot",
    "sjekker nettleseren din",
    "sikkerhetskontroll kreves",
    "bekræft, at du er et menneske",
    "bekræft, at du ikke er en robot",
    "kontrollerer din browser",
    "sikkerhedskontrol påkrævet",
    "vahvista, että olet ihminen",
    "vahvista, että et ole robotti",
    "tarkistamme selaimesi",
    "tietoturvatarkistus vaaditaan",
    "ověřte, že jste člověk",
    "potvrďte, že nejste robot",
    "kontrolujeme váš prohlížeč",
    "vyžadováno bezpečnostní ověření",
    "επιβεβαιώστε ότι είστε άνθρωπος",
    "επιβεβαιώστε ότι δεν είστε ρομπότ",
    "ελέγχουμε το πρόγραμμα περιήγησής σας",
    "απαιτείται έλεγχος ασφαλείας",
    "אנא אמת שאתה אנושי",
    "אמת שאינך רובוט",
    "בודקים את הדפדפן שלך",
    "נדרש אימות אבטחה",
)

# Localised "one moment..." page titles. Checked against the title only (not
# article body) so ordinary prose cannot trigger them.
_TITLE_CHALLENGE_MARKERS = (
    "un instant...",
    "einen moment...",
    "un momento...",
    "um momento...",
    "un attimo...",
    "een moment...",
    "chwileczkę...",
    "подождите...",
    "зачекайте...",
    "しばらくお待ちください",
    "请稍候",
    "請稍候",
    "잠시만 기다려 주십시오",
    "لحظة من فضلك",
    "bir dakika...",
    "ett ögonblick...",
    "vent et øjeblik...",
    "vent et øyeblikk...",
    "odsek...",
    "περιμένετε...",
    "אנא המתן...",
    "vui lòng chờ...",
    "กรุณารอสักครู่",
)

# Unambiguous challenge markers that are safe to look for in raw HTML when the
# extracted text is empty (client-rendered interstitial pages). Deliberately
# excludes the bare word "captcha": ordinary login/contact pages embed a
# reCAPTCHA widget without being a bot wall.
_HTML_CHALLENGE_MARKERS = (
    "cf-challenge",
    "cf-browser-verification",
    "challenge-platform",
    "challenge-running",
    "challenge-form",
    "challenge-error-text",
    "cf_chl",
    "cf-chl-",
    "just a moment...",
    "attention required! | cloudflare",
    "ddos protection by cloudflare",
    "checking if the site connection is secure",
    "checking your browser",
    "are you a robot",
    "verify you are human",
    "verify you are a human",
    "prove your humanity",
    "prove you are not a robot",
    "additional verification required",
    "complete the challenge",
    "complete the security check",
    "human verification",
    "human verification required",
    "bot verification",
    "security verification required",
    "js_challenge=1",
    "jsc_token=",
    "captcha-delivery.com",
    "geo.captcha-delivery.com",
    "px-captcha",
    "awswaf",
    "aws-waf-token",
    "arkoselabs",
    "funcaptcha",
    "incapsula incident id",
    "request unsuccessful. incapsula",
    "queue-it.net",
    "ddos-guard.net",
    "sucuri website firewall",
    "vercel security checkpoint",
    "wordfence",
)

# Best-effort vendor labels for an already-detected challenge page. Used only
# for operator context (the manual handoff screen); it never changes the
# outcome - a challenge is always ``blocked`` and is never solved or bypassed.
_CHALLENGE_VENDOR_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "recaptcha",
        ("recaptcha", "g-recaptcha", "google.com/recaptcha", "recaptcha.net"),
    ),
    ("hcaptcha", ("hcaptcha", "h-captcha", "hcaptcha.com")),
    ("arkose", ("arkoselabs", "funcaptcha", "funcaptcha.com", "arkose labs", "arkose")),
    (
        "datadome",
        (
            "datadome",
            "captcha-delivery.com",
            "geo.captcha-delivery.com",
            "datadome.co",
        ),
    ),
    (
        "perimeterx",
        (
            "perimeterx",
            "px-captcha",
            "humansecurity",
            "_pxhd",
            "px-cloud",
            "perimeterx.net",
            "px-cdn.net",
        ),
    ),
    (
        "akamai",
        (
            "akamai",
            "akamai bot manager",
            "ak_bmsc",
            "bm-verify",
            "sec-if-cpt",
            "reference #18.",
        ),
    ),
    (
        "aws-waf",
        (
            "awswaf",
            "aws-waf-token",
            "captcha.awswaf",
            "captcha.awswaf.com",
            "aws waf",
        ),
    ),
    (
        "imperva",
        (
            "incapsula",
            "_incap_ses",
            "imperva",
            "request unsuccessful. incapsula",
            "incapsula incident id",
        ),
    ),
    ("kasada", ("kasada", "kpsdk", "x-kpsdk")),
    (
        "cloudflare",
        (
            "cloudflare",
            "cf-challenge",
            "cf-browser-verification",
            "challenge-platform",
            "cdn-cgi/challenge",
            "cf_chl",
            "cf-chl-",
            "challenges.cloudflare.com",
            "turnstile",
            "just a moment...",
            "attention required!",
            "ddos protection",
            "checking if the site connection is secure",
        ),
    ),
    (
        "geetest",
        ("geetest", "captcha.geetest.com", "gee-test"),
    ),
    (
        "tencent-captcha",
        (
            "tencentcaptcha",
            "captcha.qcloud.com",
            "t.captcha.qq.com",
            "tcaptcha.com",
        ),
    ),
    (
        "aliyun-captcha",
        ("aliyuncaptcha", "aliyun-captcha", "nc_1_n1z"),
    ),
    (
        "yandex-smartcaptcha",
        ("smartcaptcha", "yandex smartcaptcha"),
    ),
    ("friendlycaptcha", ("friendlycaptcha", "friendly-captcha")),
    ("altcha", ("altcha",)),
    ("mcaptcha", ("mcaptcha",)),
    ("queue-it", ("queue-it.net", "queue-it", "queueit")),
    ("ddos-guard", ("ddos-guard", "ddosguard")),
    (
        "sucuri",
        ("sucuri website firewall", "sucuri.net", "cloudproxy"),
    ),
    (
        "vercel",
        ("vercel security checkpoint", "vercel challenge", "vercel firewall"),
    ),
    ("wordfence", ("wordfence",)),
    ("radware", ("radware bot manager", "captcha.radware.com", "radware")),
    ("variti", ("variti", "js.variti.net")),
    ("qrator", ("qrator", "qrator.net")),
    ("stormwall", ("stormwall", "stormwall.pro")),
)
# The bare word "captcha" is weak evidence: ordinary login/contact pages embed a
# reCAPTCHA widget and articles discuss CAPTCHA at length. In page text it only
# counts when the page is short and reads like an instruction; in the URL or
# title it is still treated as a challenge signal.
_WEAK_CHALLENGE_MARKER = "captcha"
_WEAK_CHALLENGE_PHRASES = (
    "verify",
    "complete the",
    "solve the",
    "prove",
    "checking",
    "confirm you",
    "to continue",
    "not a robot",
    "are you a robot",
    "human verification",
)
_WEAK_CHALLENGE_TEXT_LIMIT = 1200
# A localised prompt can legitimately sit on a page with a little boilerplate,
# but not on a multi-thousand-character article that happens to quote it.
_LOCALIZED_CHALLENGE_TEXT_LIMIT = 3000
_GENERIC_CHALLENGE_VENDOR = "generic"
_HTML_CHALLENGE_SCAN_LIMIT = 200_000


def _detect_challenge_in_html(html: str) -> bool:
    """Strong-marker-only challenge check for raw HTML (empty when unknown)."""
    if not html:
        return False
    sample = html[:_HTML_CHALLENGE_SCAN_LIMIT].lower()
    return any(marker in sample for marker in _HTML_CHALLENGE_MARKERS)


def _vendor_from_haystack(haystack: str) -> str:
    for vendor, markers in _CHALLENGE_VENDOR_MARKERS:
        if any(marker in haystack for marker in markers):
            return vendor
    return _GENERIC_CHALLENGE_VENDOR


# Whitespace runs collapsed when comparing candidate marker streams: the
# reader text normalises whitespace this way, so the prefilter must too.
_CHALLENGE_WS = re.compile(r"\s+")

# Every marker the exact detector or the raw-HTML check can match. Used only
# as a fast *candidate* prefilter for read-only document views: a hit runs the
# exact detector, a miss proves it could not have matched.
_CHALLENGE_CANDIDATE_MARKERS = tuple(
    dict.fromkeys(
        (
            *_CHALLENGE_MARKERS,
            *_LOCALIZED_CHALLENGE_MARKERS,
            *_HTML_CHALLENGE_MARKERS,
            _WEAK_CHALLENGE_MARKER,
        )
    )
)


def _may_be_challenge(html: str, url: str = "", title: str = "") -> bool:
    """Cheap superset check for challenge detection (``False`` is conclusive).

    The exact detector reads the URL, the title and the reader text, then
    falls back to strong markers in the raw HTML. Every one of those strings is
    derived from the document itself, so when no candidate marker appears in
    the URL/title, the raw HTML, the entity-decoded HTML or the decoded element
    text stream, the exact detector cannot match either. A ``True`` result is
    only a hint: the caller must run the exact detector to decide.

    Read-only document views (markdown, links, tables, ...) need the challenge
    verdict but not the reader text or element list, so they use this to skip
    the full snapshot build for ordinary pages.
    """
    if detect_challenge("", url, title):
        return True
    if _detect_challenge_in_html(html):
        return True
    if not html:
        return False
    markers = _CHALLENGE_CANDIDATE_MARKERS
    raw = _normalise_challenge_text(html)
    if any(marker in raw for marker in markers):
        return True
    try:
        from .pagemeta import parse_document

        root = parse_document(html)
    except Exception:
        root = None
    if root is None:
        # Unparseable HTML has no DOM stream; the exact detector has no reader
        # text either, but an entity-encoded marker could still exist.
        decoded = _normalise_challenge_text(_unescape_html(html))
        return any(marker in decoded for marker in markers)
    parts = list(root.itertext())
    joined = " ".join(parts)
    # The reader text joins element text with spaces and collapses runs of
    # whitespace, so test the raw concatenation, the space-joined stream and
    # the collapsed stream: each is a superset of what the detector can read.
    streams = (
        _normalise_challenge_text("".join(parts)),
        _normalise_challenge_text(joined),
        _normalise_challenge_text(_CHALLENGE_WS.sub(" ", joined)),
    )
    for text_stream in streams:
        if any(marker in text_stream for marker in markers):
            return True
    # The exact detector checks ``title + "\n" + text``; a marker could be
    # split across that boundary when the live title differs from <title>.
    combined = _normalise_challenge_text(_CHALLENGE_WS.sub(" ", f"{title} {joined}"))
    return any(marker in combined for marker in markers)


@dataclass(frozen=True, slots=True)
class VerificationPredicate:
    """A deterministic post-condition. Unobserved success is never success."""

    text_contains: str | None = None
    url_contains: str | None = None
    selector_present: str | None = None

    def is_empty(self) -> bool:
        return not (self.text_contains or self.url_contains or self.selector_present)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text_contains": self.text_contains,
            "url_contains": self.url_contains,
            "selector_present": self.selector_present,
        }


@dataclass(slots=True)
class PageObservation:
    """Bounded, JSON-ready view of a live document.

    Kept mutable on purpose: the runtime, tests and the dashboard all read the
    current page state off one object instead of re-querying the driver.
    """

    url: str = "about:blank"
    title: str = ""
    text: str = ""
    elements: list[dict[str, Any]] = field(default_factory=list)
    document_id: str = ""
    generation: int = 0
    dom_hash: str = ""
    challenge: bool = False
    challenge_vendor: str = ""
    warnings: list[str] = field(default_factory=list)
    rendered: bool = True
    # Prompt-injection signals found in the *page's own content*. This is the
    # data/instruction boundary: the text below is untrusted data, and these
    # names say how it tried to stop being data. Empty means nothing matched -
    # it is not a safety guarantee, only the absence of a known signal.
    injection: list[str] = field(default_factory=list)
    # Text pagination metadata. ``next_offset`` is non-null when the caller
    # should request the next slice to continue reading; ``text_offset`` echoes
    # where this slice began. Pages shorter than the requested window return
    # next_offset=None.
    text_offset: int = 0
    next_offset: int | None = None
    text_truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "text": self.text,
            "elements": list(self.elements),
            "document_id": self.document_id,
            "generation": self.generation,
            "dom_hash": self.dom_hash,
            "challenge": self.challenge,
            "challenge_vendor": self.challenge_vendor,
            "warnings": list(self.warnings),
            "rendered": self.rendered,
            "injection": list(self.injection),
            "text_offset": self.text_offset,
            "next_offset": self.next_offset,
            "text_truncated": self.text_truncated,
        }

    def element(self, ref: str) -> dict[str, Any] | None:
        for item in self.elements:
            if item.get("ref") == ref or item.get("selector") == ref:
                return item
        return None


def _normalise_challenge_text(value: str) -> str:
    """Fold typographic variants that differ between page templates."""
    return (
        str(value or "")
        .lower()
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u2026", "...")
        .replace("\u00a0", " ")
    )


def detect_challenge(text: str, url: str = "", title: str = "") -> bool:
    """Heuristic bot-wall detection. A challenge is ``blocked``, never success.

    Strong markers match anywhere. The bare word "captcha" in the URL is
    enough, but in the title or page text it requires a short page with
    instruction-like wording, so a long article about CAPTCHA or a login form
    that merely mentions it is not misreported as a bot wall.
    """
    lowered_title = _normalise_challenge_text(title).strip()
    if lowered_title and any(lowered_title.startswith(marker) for marker in _TITLE_CHALLENGE_MARKERS):
        return True
    if lowered_title and any(marker in lowered_title for marker in _LOCALIZED_CHALLENGE_MARKERS):
        return True
    meta = _normalise_challenge_text(f"{url}\n{title}")
    if any(marker in meta for marker in _CHALLENGE_MARKERS):
        return True
    if _WEAK_CHALLENGE_MARKER in _normalise_challenge_text(str(url or "")):
        return True
    body = _normalise_challenge_text(f"{title}\n{text}")
    if any(marker in body for marker in _CHALLENGE_MARKERS):
        return True
    if len(body) <= _LOCALIZED_CHALLENGE_TEXT_LIMIT and any(
        marker in body for marker in _LOCALIZED_CHALLENGE_MARKERS
    ):
        return True
    return (
        _WEAK_CHALLENGE_MARKER in body
        and len(body) <= _WEAK_CHALLENGE_TEXT_LIMIT
        and any(phrase in body for phrase in _WEAK_CHALLENGE_PHRASES)
    )


def classify_challenge_vendor(text: str, url: str = "", title: str = "") -> str:
    """Best-effort vendor label for a detected challenge page.

    Returns ``""`` when no challenge is detected, otherwise a stable lowercase
    label such as ``cloudflare``, ``recaptcha``, ``datadome`` or ``generic``.
    """
    if not detect_challenge(text, url, title):
        return ""
    return _vendor_from_haystack(f"{url}\n{title}\n{text}".lower())


def scroll_pixels(value: object = "") -> int:
    """Normalize a scroll value to wheel pixels.

    Models and people say ``"down"`` or ``"up"``; the wheel wants an integer.
    Direction words map to one default page step (+/-800 px), an empty value
    is a downward page, and unrecognised text fails soft to the same default
    instead of turning an otherwise valid scroll step into a crashed job.
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return 800
    if raw in {"down", "page", "pagedown", "page_down", "down_page"}:
        return 800
    if raw in {"up", "pageup", "page_up", "up_page"}:
        return -800
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 800


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def _entry_host(entry: str) -> str:
    """Reduce one allowlist entry to a bare hostname.

    Callers reasonably write either ``example.com`` or the URL they are about to
    visit (``https://example.com:8443/path``). Comparing the raw string against a
    hostname made the second form match nothing, which surfaced as a bogus
    "redirected outside the allowlist" error on a navigation that never
    redirected. Parse whatever was given down to its host.
    """
    raw = str(entry).strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        candidate = raw
    elif raw.startswith("//"):
        candidate = raw  # protocol-relative, already has an authority
    else:
        candidate = "//" + raw
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        host = raw
    return host.lstrip(".").rstrip(".")


def host_allowed(host: str, allowed: list[str] | tuple[str, ...]) -> bool:
    """True when ``host`` is inside the allowlist.

    Matching is suffix-safe: ``docs.example.com`` matches ``example.com`` and
    ``notexample.com`` does not. Entries may be bare hosts or full URLs; both
    reduce to the same hostname. An empty allowlist means *no restriction*,
    which is the documented meaning of "any public host"; egress is still
    governed by ``DestinationPolicy`` in that case.
    """
    host = (host or "").lower().strip().rstrip(".")
    if not allowed:
        return True
    for entry in allowed:
        entry_host = _entry_host(entry)
        if not entry_host:
            continue
        if host == entry_host or host.endswith("." + entry_host):
            return True
    return False


def _url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def resolve_node(node: str, elements: list[dict[str, Any]] | None) -> str:
    """Turn a snapshot ref (``e3``) into the CSS selector that reaches it.

    A ref is only meaningful against the observation it came from. Without this
    mapping the real engine hands ``e3`` straight to Playwright as a CSS type
    selector, which matches nothing and silently times out - the exact failure
    mode that makes an agent retry a click forever.
    """
    ref = (node or "").strip()
    if not ref or re.fullmatch(r"e\d+", ref) is None:
        return node
    for item in elements or []:
        if str(item.get("ref") or "") == ref:
            return str(item.get("selector") or "") or node
    return node


def fatal_redirect(original: str, final: str, allowed: list[str]) -> str | None:
    """Return the offending host when a navigation left the allowlist.

    ``navigate`` checks the URL it was given. A 302 to another host is a
    different request, so the post-navigation URL has to be checked too or the
    allowlist is advisory.
    """
    if not allowed:
        return None
    start = _url_host(original)
    end = _url_host(final)
    if not end or host_allowed(end, allowed):
        return None
    return end or start


# A stable, minimal browser fingerprint. Not a detector-defeating stack: it
# removes the one flag every site reads first (``navigator.webdriver``) and
# makes the runtime look like a normal Chrome to the cheap checks that would
# otherwise serve a challenge page instead of content.
_STEALTH_INIT = """
(() => {
  try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  } catch (e) {}
  try {
    if (!window.chrome) {
      Object.defineProperty(window, 'chrome', {
        value: { runtime: {}, app: { isInstalled: false } },
      });
    }
  } catch (e) {}
  try {
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
  } catch (e) {}
  try {
    Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
  } catch (e) {}
})();
"""


class BrowserAdapter(Protocol):
    """What the runtime needs from a browser. Nothing else."""

    name: str

    async def new_page(self, *, allowed_domains: list[str]) -> Any: ...

    async def close_page(self, page: Any) -> None: ...

    async def navigate(self, page: Any, url: str) -> None: ...

    async def observe(self, page: Any, *, max_chars: int) -> PageObservation: ...

    async def extract(self, page: Any, schema: dict[str, Any], *, base_url: str = "") -> dict[str, Any]: ...

    async def act(self, page: Any, kind: ActionKind, *, node: str = "", value: str = "") -> None: ...

    async def close(self) -> None: ...

    async def reveal(self, page: Any) -> bool: ...


# ``reveal`` surfaces the session's window for an explicit manual takeover and
# returns True only when a window was actually shown. Headless engines return
# False; the runtime treats a missing ``reveal`` the same way, so a minimal
# adapter keeps working and the takeover still pauses the agent.


# --- fake engine ----------------------------------------------------------------


@dataclass(slots=True)
class FakePage:
    """A page that never leaves memory. Drives every deterministic test."""

    url: str = "about:blank"
    title: str = ""
    text: str = ""
    challenge: bool = False
    document_id: str = ""
    generation: int = 0
    elements: list[dict[str, Any]] = field(default_factory=list)
    dom_hash: str = ""
    allowed_domains: list[str] = field(default_factory=list)
    html: str = ""
    last_eval: Any = None


class FakeBrowserEngine:
    """Deterministic adapter used by tests and by ``--dry-run`` diagnostics."""

    name = "fake"

    def __init__(self, settings: Settings | None = None):
        self.s = settings
        self.pages: list[FakePage] = []
        self.dispatched: list[tuple[str, str, str]] = []
        self.revealed: list[FakePage] = []
        self._seq = 0

    def capabilities(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "engine": "fake",
            "javascript": True,
            "rendered": True,
            "interactive": True,
            "screenshot": False,
            "pdf": False,
            "cookies": False,
            "evaluate": True,
        }

    async def reveal(self, page: FakePage) -> bool:
        self.revealed.append(page)
        return True

    async def new_page(self, *, allowed_domains: list[str] | None = None) -> FakePage:
        self._seq += 1
        page = FakePage(
            document_id=f"doc-{self._seq}",
            allowed_domains=list(allowed_domains or []),
        )
        page.dom_hash = _digest(page.document_id)
        self.pages.append(page)
        return page

    async def close_page(self, page: FakePage) -> None:
        if page in self.pages:
            self.pages.remove(page)

    async def navigate(self, page: FakePage, url: str) -> None:
        page.url = url
        page.generation += 1
        page.document_id = f"doc-{self._seq}-{page.generation}"
        page.dom_hash = _digest(page.document_id, url)
        page.challenge = detect_challenge(page.text, url, page.title)

    async def observe(self, page: FakePage, *, max_chars: int = 8000) -> PageObservation:
        page.challenge = page.challenge or detect_challenge(page.text, page.url, page.title)
        vendor = _vendor_from_haystack(f"{page.url}\n{page.title}\n{page.text}".lower()) if page.challenge else ""
        return PageObservation(
            url=page.url,
            title=page.title,
            text=page.text[:max_chars],
            elements=list(page.elements),
            document_id=page.document_id,
            generation=page.generation,
            dom_hash=page.dom_hash,
            challenge=page.challenge,
            challenge_vendor=vendor,
        )

    async def extract(self, page: FakePage, schema: dict[str, Any], *, base_url: str = "") -> dict[str, Any]:
        html_text = page.html or f"<html><body><p>{page.text}</p></body></html>"
        return extract_from_html(html_text, schema, base_url=base_url or page.url)

    async def act(self, page: FakePage, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        self.dispatched.append((kind.value, node, value))
        if kind is ActionKind.EVALUATE:
            page.last_eval = {"expression": value, "value": None}
            return
        if kind in {ActionKind.CLICK, ActionKind.SUBMIT, ActionKind.CHECK}:
            page.generation += 1
            page.document_id = f"{page.document_id}-{page.generation}"
            page.dom_hash = _digest(page.document_id)

    def content(self, page: FakePage) -> str:
        return page.html or f"<html><body><p>{page.text}</p></body></html>"

    async def close(self) -> None:
        self.pages.clear()


# --- real engine ----------------------------------------------------------------


class BrowserEngine:
    """A browser process factory; every session receives an isolated context."""

    name = "chromium"

    def __init__(self, settings: Settings):
        self.s = settings
        self.policy = DestinationPolicy(settings)
        self.headers = HeaderRotator(accept_language=settings.accept_language)
        self._visible = bool(getattr(settings, "browser_visible", False))
        self.adblock_enabled = bool(getattr(settings, "browser_adblock_enabled", True))
        self.adblock_cosmetic = bool(getattr(settings, "browser_adblock_cosmetic", True))
        self.adblocker = AdBlocker.from_settings(settings) if self.adblock_enabled else None
        # Bounded evidence counters: how many requests the ad/tracker filter
        # actually aborted, by match source, and which hosts it stopped.
        self._adblock_metrics: dict[str, Any] = {
            "checked": 0,
            "blocked": 0,
            "sources": {},
            "blocked_hosts": {},
            "blocked_samples": [],
        }
        self._pw: Any = None
        self._browser: Any = None
        self._proxy: BrowserEgressProxy | None = None
        self._lock = asyncio.Lock()

    def capabilities(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "engine": "chromium",
            "javascript": True,
            "rendered": True,
            "interactive": True,
            "screenshot": True,
            "pdf": True,
            "cookies": True,
            "evaluate": True,
            "network_isolation": "loopback egress proxy + route policy + adblock",
        }

    def _configure_temp(self) -> None:
        """Point Playwright's driver at a writable temp directory.

        The driver (Node) creates ``playwright-artifacts-*`` / profile dirs with
        ``mkdtemp`` under the process temp, and the launch fails with ``EPERM``
        before Chromium starts when that directory is not writable. The driver
        inherits ``os.environ`` from this process, so setting ``TEMP``/``TMP``
        here fixes the cause while keeping the isolated ``launch()`` path and its
        per-session contexts. This is a process-wide mutation; it only happens
        when ``browser_temp_dir`` is explicitly configured.
        """
        if not self.s.browser_temp_dir:
            return
        base = Path(self.s.browser_temp_dir)
        base.mkdir(parents=True, exist_ok=True)
        os.environ.update({"TEMP": str(base), "TMP": str(base), "TMPDIR": str(base)})

    async def _ensure(self) -> Any:
        if self._browser is not None:
            return self._browser
        async with self._lock:
            if self._browser is not None:
                return self._browser
            from playwright.async_api import async_playwright  # type: ignore[import-not-found,unused-ignore]

            proxy = BrowserEgressProxy(self.s, self.policy)
            proxy_url = await proxy.start()
            self._proxy = proxy
            args = [
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-extensions",
                "--disable-sync",
                "--disable-quic",
                "--dns-prefetch-disable",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--proxy-bypass-list=<-loopback>",
            ]
            self._configure_temp()
            try:
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    # Background by default: no window, no desktop focus. Only
                    # an explicit WEBLENS_BROWSER_VISIBLE=true launches headed,
                    # and even then it is a separate process and profile from
                    # whatever browser the user is running.
                    headless=not self._visible,
                    proxy={"server": proxy_url},
                    args=args,
                )
            except Exception:
                await self._stop_process()
                raise
            return self._browser

    async def reveal(self, page: Any) -> bool:
        """Surface the session window for a manual takeover, if one exists.

        A headless browser has no window to show: saying otherwise would tell
        the operator to look at a desktop that has nothing on it. Only a browser
        launched with ``browser_visible`` is brought to the front, and only on
        an explicit handoff request - never on ordinary work.
        """
        if self._browser is None or not self._visible:
            return False
        try:
            await page.bring_to_front()
            return True
        except Exception:
            return False

    async def new_page(self, *, allowed_domains: list[str] | None = None) -> Any:
        await self._ensure()
        assert self._browser is not None
        context = await self._browser.new_context(
            java_script_enabled=True,
            service_workers="block",
            accept_downloads=False,
            ignore_https_errors=False,
            viewport={"width": 1366, "height": 900},
            **self.headers.browser_context_kwargs("default", locale="en-US"),
        )
        try:
            page = await context.new_page()
            page.set_default_timeout(self.s.browser_timeout_s * 1000)
            with contextlib.suppress(Exception):
                await context.add_init_script(_STEALTH_INIT)
            if self.adblock_enabled and self.adblock_cosmetic:
                generic_css = self.adblocker.generic_cosmetic_css() if self.adblocker is not None else None
                skip_rules = (
                    self.adblocker.generic_cosmetic_skip_rules() if self.adblocker is not None else []
                )
                with contextlib.suppress(Exception):
                    await context.add_init_script(
                        cosmetic_init_script(generic_css, skip_rules=skip_rules)
                        if generic_css is not None
                        else cosmetic_init_script(skip_rules=skip_rules)
                    )
            page._weblens_state = {
                "generation": 0,
                "document_id": "doc-1",
                "allowed": list(allowed_domains or []),
                "url": str(getattr(page, "url", "") or ""),
            }

            def _request_page(request: Any) -> Any:
                frame = getattr(request, "frame", None)
                if frame is None:
                    return None
                owner = getattr(frame, "page", None)
                if callable(owner):
                    owner = owner()
                return owner

            async def route_handler(route: Any) -> None:
                try:
                    request = route.request
                    owner = _request_page(request)
                    if owner is not None and owner is not page:
                        # A popup/new tab is not part of the agent session.
                        # Abort its traffic and close it instead of letting an
                        # unexpected page inherit the session's cookies and
                        # continue browsing outside the observation boundary.
                        await route.abort()
                        with contextlib.suppress(Exception):
                            await owner.close()
                        return
                    parts = urlsplit(request.url)
                    if parts.scheme not in {"http", "https"} or parts.username or parts.password:
                        await route.abort()
                        return
                    self.policy.check_hostname(parts.hostname or "")
                    self.policy.check_port(parts.port or (443 if parts.scheme == "https" else 80))
                    # The session allowlist is not only checked before
                    # ``navigate``: a click, form post or script redirect can
                    # issue a request the runtime never sees. Abort it here, so
                    # the allowlist is a network boundary rather than advice.
                    state = getattr(owner if owner is not None else page, "_weblens_state", None)
                    if not isinstance(state, dict):
                        # Fail closed: without session state the allowlist
                        # cannot be enforced, so never continue the request.
                        await route.abort()
                        return
                    allowed = list(state.get("allowed") or [])
                    if not host_allowed(parts.hostname or "", allowed):
                        await route.abort()
                        return
                    if request.resource_type in {"image", "media", "font", "stylesheet"}:
                        await route.abort()
                        return
                    blocker = getattr(self, "adblocker", None)
                    if blocker is not None:
                        page_url = ""
                        frame = getattr(request, "frame", None)
                        if frame is not None:
                            page_url = str(getattr(frame, "url", "") or "")
                        if not page_url and isinstance(state, dict):
                            page_url = str(state.get("url") or "")
                        if not page_url:
                            page_url = str(getattr(page, "url", "") or "")
                        match = blocker.match_url(
                            request.url,
                            resource_type=request.resource_type,
                            page_url=page_url,
                        )
                        self._record_adblock(request.url, match.source, blocked=match.blocked)
                        if match.blocked:
                            await route.abort()
                            return
                    await route.continue_()
                except Exception:
                    await route.abort()

            async def popup_handler(popup: Any) -> None:
                if popup is page:
                    return
                with contextlib.suppress(Exception):
                    await popup.close()

            # Context-level routing covers the main page *and* any popup or
            # extra tab created by page script; page-level routes only saw the
            # original page and left popups unfiltered. The popup listener
            # additionally closes unexpected pages outright.
            await context.route("**/*", route_handler)
            if hasattr(context, "on"):
                context.on("page", popup_handler)
            return page
        except Exception:
            # A failure after ``new_context`` would otherwise leak the context
            # (and its process/storage state) until the entire engine stops.
            with contextlib.suppress(Exception):
                await context.close()
            raise

    def _record_adblock(self, url: str, source: str, *, blocked: bool) -> None:
        """Update bounded ad-block evidence counters for one checked request."""
        metrics = getattr(self, "_adblock_metrics", None)
        if not isinstance(metrics, dict):
            return
        metrics["checked"] = int(metrics.get("checked", 0)) + 1
        if not blocked:
            return
        metrics["blocked"] = int(metrics.get("blocked", 0)) + 1
        sources = metrics.setdefault("sources", {})
        sources[source or "rule"] = int(sources.get(source or "rule", 0)) + 1
        try:
            host = str(urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        if host:
            hosts = metrics.setdefault("blocked_hosts", {})
            if host in hosts or len(hosts) < 500:
                hosts[host] = int(hosts.get(host, 0)) + 1
            samples = metrics.setdefault("blocked_samples", [])
            if len(samples) < 100:
                # Same URL redaction as observations/evidence: blocked tracker
                # URLs routinely carry session or token query parameters.
                samples.append(redact_url(url)[:300])

    def adblock_metrics(self) -> dict[str, Any]:
        """Copy of the ad/tracker filter counters for this engine process.

        ``checked`` counts requests that reached the filter (static assets such
        as images/media/fonts/stylesheets are aborted earlier by the engine's
        subresource boundary and are not included). ``sources`` maps the
        deciding rule kind (``host``, ``rule``, ``important-rule``) to counts.
        """
        metrics = getattr(self, "_adblock_metrics", None)
        if not isinstance(metrics, dict):
            return {"checked": 0, "blocked": 0, "sources": {}, "blocked_hosts": {}, "blocked_samples": []}
        return {
            "checked": int(metrics.get("checked", 0)),
            "blocked": int(metrics.get("blocked", 0)),
            "sources": dict(metrics.get("sources", {})),
            "blocked_hosts": dict(metrics.get("blocked_hosts", {})),
            "blocked_samples": list(metrics.get("blocked_samples", [])),
        }

    async def close_page(self, page: Any) -> None:
        context = getattr(page, "context", None)
        try:
            await page.close()
        finally:
            # Each page owns a fresh browser context (profile/storage); closing
            # only the page would keep the context alive until process exit.
            if context is not None:
                with contextlib.suppress(Exception):
                    await context.close()

    async def _apply_site_cosmetic(self, page: Any, url: str) -> None:
        """Inject domain-specific cosmetic CSS after the document lands."""
        if not (getattr(self, "adblock_enabled", False) and getattr(self, "adblock_cosmetic", False)):
            return
        blocker = getattr(self, "adblocker", None)
        if blocker is None:
            return
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            return
        css = blocker.cosmetic_css_for(host)
        if not css:
            return
        with contextlib.suppress(Exception):
            await page.evaluate(site_cosmetic_script(css))

    async def _settle(self, page: Any) -> None:
        """Wait briefly for a dynamic page to stop moving, without hanging.

        Three bounded signals, first one to finish wins: ``networkidle`` (the
        browser's own request quiescence), then a DOM stability probe. Endless
        polling beacons, animations and spinners never resolve network idle, so
        the probe ignores an unchanged node count after a short quiet window and
        always returns within ``browser_settle_timeout_s``. This is deliberately
        simpler than a virtual-time engine heuristic; it removes the most common
        local-LLM failure (acting on a half-rendered page) without unbounded
        waits.
        """
        timeout_s = float(getattr(self.s, "browser_settle_timeout_s", 2.5) or 0.0)
        if timeout_s <= 0:
            return
        deadline = time.monotonic() + timeout_s
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=min(remaining_ms, int(timeout_s * 1000)))
        last: tuple[Any, ...] | None = None
        stable = 0
        while time.monotonic() < deadline:
            probe: Any = None
            with contextlib.suppress(Exception):
                probe = await page.evaluate(
                    "() => [document.readyState, document.querySelectorAll('*').length,"
                    " document.querySelectorAll('[aria-busy=\"true\"]').length]"
                )
            if not isinstance(probe, (list, tuple)):
                # A stub page without a DOM cannot report stability: skip the
                # probe rather than treating the missing value as settled.
                if last is None:
                    with contextlib.suppress(Exception):
                        await page.wait_for_timeout(100)
                return
            current = tuple(probe)
            busy = bool(current[2]) if len(current) > 2 else False
            if current == last and not busy:
                stable += 1
                if stable >= 2:
                    return
            else:
                stable = 0
                last = current
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(120)

    async def screenshot(self, page: Any) -> bytes | None:
        """PNG of the current viewport, or ``None`` when the driver has no renderer."""
        shot = getattr(page, "screenshot", None)
        if not callable(shot):
            return None
        try:
            # Bind the call first: pyright narrows a ``callable()``-checked
            # value to ``(...) -> object``, which is not awaitable.
            pending: Any = shot(type="png")
            image = await pending
        except Exception:
            return None
        return bytes(image) if isinstance(image, (bytes, bytearray)) else None

    async def pdf(self, page: Any) -> bytes | None:
        """PDF of the current document (headless Chromium only)."""
        maker = getattr(page, "pdf", None)
        if not callable(maker) or bool(getattr(self, "_visible", False)):
            return None
        try:
            pending: Any = maker(format="A4", print_background=False)
            data = await pending
        except Exception:
            return None
        return bytes(data) if isinstance(data, (bytes, bytearray)) else None

    async def content(self, page: Any) -> str:
        """Full HTML source of the current document (bounded by the runtime)."""
        getter = getattr(page, "content", None)
        if not callable(getter):
            return ""
        try:
            pending: Any = getter()
            html_text = await pending
        except Exception:
            return ""
        return html_text if isinstance(html_text, str) else ""

    async def cookies(self, page: Any) -> list[dict[str, Any]]:
        """Cookies visible to this session's isolated browser context."""
        context = getattr(page, "context", None)
        getter = getattr(context, "cookies", None)
        if not callable(getter):
            return []
        try:
            pending: Any = getter()
            raw = await pending
        except Exception:
            return []
        return [dict(item) for item in raw or [] if isinstance(item, dict)] if isinstance(raw, list) else []

    async def navigate(self, page: Any, url: str) -> None:
        self.policy.check_url(url)
        await page.goto(url, wait_until="domcontentloaded", timeout=self.s.browser_timeout_s * 1000)
        landed_url = str(getattr(page, "url", "") or url)
        await self._apply_site_cosmetic(page, landed_url)
        await self._settle(page)
        state = getattr(page, "_weblens_state", None)
        if isinstance(state, dict):
            state["generation"] = int(state.get("generation", 0)) + 1
            state["document_id"] = f"doc-{state['generation']}"
            state["url"] = landed_url
            # A redirect is a second request to a host the caller never named.
            # Check where we actually landed, not just where we asked to go.
            allowed = list(state.get("allowed") or [])
            offender = fatal_redirect(url, str(getattr(page, "url", "")), allowed)
            if offender is not None:
                raise BrowserDomainBlocked(
                    f"navigation was redirected to {offender!r}, outside this session's allowlist",
                    code=None,
                )

    async def observe(self, page: Any, *, max_chars: int = 8000) -> PageObservation:
        from ..agent_browser.snapshot import build_snapshot

        html = ""
        with contextlib.suppress(Exception):
            html = await page.content()
        snap = build_snapshot(html, page.url, max_tokens=max(200, max_chars // 4), rendered=True)
        state = getattr(page, "_weblens_state", {}) or {}
        current_url = str(getattr(page, "url", "") or "")
        if isinstance(state, dict) and state.get("url") != current_url:
            # A click or submit can navigate without going through ``navigate``
            # (a form post, a link, a script redirect). The URL moving is a new
            # document: advance the generation so every action prepared against
            # the previous page is rejected as stale instead of being dispatched
            # against whatever now occupies the same node label.
            state["generation"] = int(state.get("generation", 0)) + 1
            state["document_id"] = f"doc-{state['generation']}"
            state["url"] = current_url
            await self._apply_site_cosmetic(page, current_url)
        text = (snap.text or "")[:max_chars]
        challenge = detect_challenge(text, page.url, snap.title) or _detect_challenge_in_html(html)
        vendor = ""
        if challenge:
            haystack = (f"{page.url}\n{snap.title}\n{text}\n{html[:_HTML_CHALLENGE_SCAN_LIMIT]}").lower()
            vendor = _vendor_from_haystack(haystack)
        return PageObservation(
            url=page.url,
            title=snap.title,
            text=text,
            elements=[e.model_dump() for e in snap.elements],
            document_id=str(state.get("document_id", "doc-1")),
            generation=int(state.get("generation", 0)),
            dom_hash=_digest(html),
            challenge=challenge,
            challenge_vendor=vendor,
            warnings=list(snap.warnings),
        )

    async def observe_document(self, page: Any, *, max_chars: int = 8000) -> PageObservation:
        """Lightweight observation for read-only document views.

        Returns the same URL, title, document identity and challenge verdict
        as ``observe`` without building the reader text or element snapshot,
        which those views never use. Falls back to ``observe`` whenever a
        challenge marker is present so the exact detector decides.
        """
        from ..agent_browser.snapshot import document_title

        html = ""
        with contextlib.suppress(Exception):
            html = await page.content()
        state = getattr(page, "_weblens_state", {}) or {}
        current_url = str(getattr(page, "url", "") or "")
        if isinstance(state, dict) and state.get("url") != current_url:
            # Same generation accounting as ``observe``: a click, form post or
            # script redirect that moved the URL is a new document.
            state["generation"] = int(state.get("generation", 0)) + 1
            state["document_id"] = f"doc-{state['generation']}"
            state["url"] = current_url
            await self._apply_site_cosmetic(page, current_url)
        title = document_title(html)
        if _may_be_challenge(html, current_url, title):
            return await self.observe(page, max_chars=max_chars)
        return PageObservation(
            url=page.url,
            title=title,
            text="",
            elements=[],
            document_id=str(state.get("document_id", "doc-1")),
            generation=int(state.get("generation", 0)),
            dom_hash=_digest(html),
            challenge=False,
            challenge_vendor="",
        )

    async def extract(self, page: Any, schema: dict[str, Any], *, base_url: str = "") -> dict[str, Any]:
        html_text = await page.content()
        page_url = base_url or str(getattr(page, "url", "") or "")
        return extract_from_html(html_text, schema, base_url=page_url)

    async def act(self, page: Any, kind: ActionKind, *, node: str = "", value: str = "") -> None:
        if kind is ActionKind.NAVIGATE:
            await self.navigate(page, value or node)
            return
        if kind in {ActionKind.READ, ActionKind.EXTRACT, ActionKind.SCREENSHOT}:
            return
        if kind is ActionKind.EVALUATE:
            # Page-context JS. The runtime gates this behind an explicit opt-in
            # setting *and* an approval ticket before the call reaches here; the
            # result is kept on the page for the runtime to read back.
            result = await page.evaluate(value or "undefined")
            with contextlib.suppress(Exception):
                page._weblens_last_eval = result
            return
        if kind is ActionKind.WAIT:
            await page.wait_for_timeout(min(int(value or 1000), 10000))
            return
        if kind is ActionKind.SCROLL:
            await page.mouse.wheel(0, scroll_pixels(value))
            return
        if kind is ActionKind.BACK:
            await page.go_back()
            self._enforce_landing(page)
            return
        if kind is ActionKind.FORWARD:
            await page.go_forward()
            self._enforce_landing(page)
            return
        if kind is ActionKind.RELOAD:
            await page.reload()
            self._enforce_landing(page)
            return
        target = await self._resolve_target(page, node)
        locator = page.locator(target).first
        if kind is ActionKind.CLICK:
            await locator.click(timeout=self.s.browser_timeout_s * 1000)
        elif kind is ActionKind.TYPE:
            await locator.fill(value)
        elif kind is ActionKind.PRESS:
            await locator.press(value or "Enter")
        elif kind is ActionKind.SUBMIT:
            await locator.press("Enter")
        elif kind is ActionKind.SELECT:
            await locator.select_option(label=value)
        elif kind is ActionKind.CHECK:
            if str(value or "").strip().lower() in {"false", "0", "no", "off", "uncheck"}:
                await locator.uncheck(timeout=self.s.browser_timeout_s * 1000)
            else:
                await locator.check(timeout=self.s.browser_timeout_s * 1000)
        elif kind is ActionKind.HOVER:
            await locator.hover()
        else:
            raise ValueError(f"unsupported action: {kind}")  # pragma: no cover - ActionKind is exhaustive
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=self.s.browser_timeout_s * 1000)
        if kind in {ActionKind.CLICK, ActionKind.SUBMIT, ActionKind.PRESS, ActionKind.CHECK}:
            self._enforce_landing(page)

    @staticmethod
    def _enforce_landing(page: Any) -> None:
        """Refuse to keep using a page an action navigated off the allowlist."""
        state = getattr(page, "_weblens_state", None)
        if not isinstance(state, dict):
            return
        allowed = list(state.get("allowed") or [])
        current = str(getattr(page, "url", "") or "")
        offender = fatal_redirect(str(state.get("url") or current), current, allowed)
        if offender is not None:
            raise BrowserDomainBlocked(
                f"action navigated to {offender!r}, outside this session's allowlist",
                code=None,
            )

    async def _resolve_target(self, page: Any, node: str) -> str:
        """Map a snapshot ref to its CSS selector using the live document.

        The caller is told to act on ``e3``. Playwright has never heard of that
        ref, so an unresolved ref would be used as a CSS type selector, match
        nothing, and hang until timeout. Resolve it against the current snapshot
        instead. A ref that no longer exists raises rather than clicking
        whatever happens to be first on the page.
        """
        if re.fullmatch(r"e\d+", (node or "").strip()) is None:
            return node
        try:
            observation = await self.observe(page, max_chars=self.s.browser_max_text_chars)
        except Exception:
            return node
        resolved = resolve_node(node, observation.elements)
        if resolved == node:
            raise BrowserStaleElement(
                f"element ref {node!r} is not present in the current document; observe again before acting",
                code=None,
            )
        return resolved

    async def _stop_process(self) -> None:
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._pw is not None:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None
        if self._proxy is not None:
            with contextlib.suppress(Exception):
                await self._proxy.close()
            self._proxy = None

    async def close(self) -> None:
        async with self._lock:
            await self._stop_process()


def is_mutating(
    node_name: str,
    node_href: str = "",
    kind: ActionKind | None = None,
    *,
    elements: list[dict[str, Any]] | None = None,
) -> bool:
    """True when an action could spend money, delete data or send a message.

    ``node_name`` may be a CSS selector, visible text, *or* a snapshot ref such
    as ``e3``. A ref is resolved against ``elements`` first: matching only the
    literal string ``"e3"`` against ``MUTATING_WORDS`` would silently let a
    "Buy now" button through as a read-only click. That gap is the whole reason
    this function takes the element list.
    """
    if kind in {ActionKind.SUBMIT, ActionKind.SELECT, ActionKind.CHECK, ActionKind.EVALUATE}:
        return True
    probes: list[str] = [node_name, node_href]

    ref = (node_name or "").strip()
    if elements and re.fullmatch(r"e\d+", ref):
        for item in elements:
            if item.get("ref") == ref:
                probes.extend(str(item.get(key) or "") for key in ("name", "href", "placeholder", "input_type", "role"))
                # An element that is itself a submit control is consequential
                # regardless of what it is called.
                if str(item.get("input_type") or "").lower() in {"submit", "image"}:
                    return True
                if str(item.get("role") or "").lower() == "form":
                    return True
                break

    probe = " ".join(probes).lower()
    return any(word in probe for word in MUTATING_WORDS)


def epoch_now() -> float:
    return time.time()


def build_browser_adapter(settings: Any) -> Any:
    """Construct the engine selected by ``settings.browser_backend``.

    ``chromium`` (default) keeps the existing Playwright-launched engine;
    ``native`` selects WebLens' own static reader; ``cdp`` attaches to an
    external browser at ``browser_cdp_url``; ``devtools`` selects WebLens' own
    stdlib DevTools-protocol engine, which launches a local Chrome/Chromium/Edge
    without Playwright or Node. Imports are lazy so a native or fake deployment
    never loads Playwright.
    """
    backend = str(getattr(settings, "browser_backend", "chromium") or "chromium").strip().lower()
    if backend == "native":
        from .native import NativeEngine

        return NativeEngine(settings)
    if backend == "cdp":
        from .cdp import CDPEngine

        return CDPEngine(settings)
    if backend == "devtools":
        from .devtools_engine import DevToolsEngine

        return DevToolsEngine(settings)
    return BrowserEngine(settings)


__all__ = [
    "ALWAYS_APPROVAL_ACTIONS",
    "ActionKind",
    "BrowserAdapter",
    "BrowserEngine",
    "FakeBrowserEngine",
    "FakePage",
    "MUTATING_WORDS",
    "PageObservation",
    "READ_ONLY_ACTIONS",
    "VerificationPredicate",
    "build_browser_adapter",
    "classify_challenge_vendor",
    "detect_challenge",
    "is_mutating",
]

_ = re  # kept for future selector normalisation; import is intentional
