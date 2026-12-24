"""Explicit coverage for the declared boundaries of the ad filter and challenges.

These tests pin what WebLens deliberately does *not* do, so changes cannot
silently cross a boundary or over-block:

* No CAPTCHA/challenge solving or bypass; detection only reports a wall.
* Filter lists are local files only; URL-shaped entries are never fetched.
* First-party/self-hosted ads are not guaranteed: the page host still loads.
* Unsupported filter syntax is skipped conservatively instead of over-blocking.
* Strict-CSP cosmetic delivery never injects page-world script.
* Unicode (IDNA) hosts match punycode rules; IP literals have no parent domain.
"""

from __future__ import annotations

from weblens.browser.adblock import AdBlocker, cosmetic_init_script, normalize_domain
from weblens.browser.engine import detect_challenge

# --- filter lists are local files only -----------------------------------------


def test_filter_list_urls_are_never_fetched() -> None:
    blocker = AdBlocker(
        filter_list_paths=(
            "https://example.com/easylist.txt",
            "http://127.0.0.1:9/list.txt",
            "ftp://example.com/easyprivacy.txt",
        )
    )
    assert blocker.filter_list_rules == 0
    assert len([w for w in blocker.warnings if "filter list not found" in w]) == 3
    # The URL text must not itself be treated as a rule or a resource to load.
    assert blocker.blocks_url("https://example.com/easylist.txt") is False


def test_filter_list_bom_and_crlf_are_tolerated() -> None:
    blocker = AdBlocker(filter_lists=("\ufeff! list header\r\n||ads.example.test^\r\n",))
    assert blocker.blocks_host("ads.example.test") is True


# --- first-party ads are out of scope -------------------------------------------


def test_first_party_page_host_and_content_are_not_blocked() -> None:
    blocker = AdBlocker(bundled_lists=True)
    for host in ("www.nytimes.com", "www.bbc.com", "news.example.test"):
        assert blocker.blocks_host(host) is False, host
        assert (
            blocker.blocks_url(
                f"https://{host}/sponsored/story",
                resource_type="document",
                page_url=f"https://{host}/",
            )
            is False
        )


# --- unsupported filter syntax is skipped conservatively ------------------------


def test_unsupported_filter_options_are_skipped_conservatively() -> None:
    blocker = AdBlocker(
        filter_lists=(
            "||cdn.example.test^$removeparam=utm_source\n"
            "||cdn.example.test^$csp=script-src\n"
            "||cdn.example.test^$genericblock\n"
            "||cdn.example.test^$match-case\n"
            "||cdn.example.test^$popup\n"
            "||cdn.example.test^$object-subrequest\n"
            "||cdn.example.test^$denyallow=other.test\n"
        )
    )
    # Every line was rejected instead of being turned into an over-broad rule.
    assert blocker.filter_list_rules == 0
    assert blocker.blocks_url("https://cdn.example.test/app.js") is False
    # A bare string is still treated as one list, never as one list per character.
    one = AdBlocker(filter_lists="||cdn.example.test^\n")
    assert one.filter_list_rules == 1
    assert one.blocks_url("https://cdn.example.test/app.js") is True


# --- Unicode hosts and IP literals ----------------------------------------------


def test_unicode_domains_are_normalized_to_idna_ascii() -> None:
    assert normalize_domain("bücher.example") == "xn--bcher-kva.example"
    assert normalize_domain("*.BÜCHER.example") == "xn--bcher-kva.example"
    assert normalize_domain("https://BÜCHER.example:8443/path") == "xn--bcher-kva.example"


def test_unicode_urls_match_punycode_filter_rules_in_both_directions() -> None:
    punycode_rule = AdBlocker(("xn--bcher-kva.example",))
    assert punycode_rule.blocks_url("https://bücher.example/ad.js") is True
    assert punycode_rule.blocks_url("https://sub.bücher.example/ad.js") is True
    assert punycode_rule.blocks_host("bücher.example") is True

    unicode_rule = AdBlocker(("bücher.example",))
    assert unicode_rule.blocks_url("https://xn--bcher-kva.example/ad.js") is True


def test_ip_literals_do_not_match_parent_suffix_rules() -> None:
    blocker = AdBlocker(("4", "3.4", "example.com"))
    assert blocker.blocks_host("1.2.3.4") is False
    assert blocker.blocks_url("http://1.2.3.4/ad.js") is False

    exact = AdBlocker(("1.2.3.4",))
    assert exact.blocks_url("http://1.2.3.4/ad.js") is True
    assert exact.blocks_url("http://1.2.3.5/ad.js") is False


# --- challenge detection precision (never bypass) -------------------------------


def test_challenge_detection_still_flags_real_walls() -> None:
    assert detect_challenge("Please verify you are human") is True
    assert detect_challenge("Please complete the CAPTCHA to continue.") is True
    assert detect_challenge("", "https://x.test/captcha") is True
    assert detect_challenge("Use g-recaptcha to continue", "https://x.test/") is True
    assert detect_challenge("", "", "Just a moment...") is True


def test_challenge_detection_avoids_article_and_login_false_positives() -> None:
    article = (
        "CAPTCHA is a test used to verify that a user is human. "
        "Sites embed reCAPTCHA or hCaptcha widgets on ordinary forms. "
    ) * 40
    assert detect_challenge(article, "https://encyclopedia.example/article", "CAPTCHA - Encyclopedia") is False
    # A login form that merely asks for the code is not a bot wall by itself.
    assert detect_challenge("Enter the captcha code shown above.", "https://shop.test/login", "Sign in") is False


# --- strict-CSP cosmetic delivery -----------------------------------------------


def test_cosmetic_init_script_contains_local_csp_fallbacks() -> None:
    script = cosmetic_init_script(".ad{display:none!important;}", "custom-id")
    assert "adoptedStyleSheets" in script
    assert "MutationObserver" in script
    assert "display:none" in script
    assert "custom-id" in script
    # The fallback works by applying the same CSS display rule through the DOM;
    # it never evaluates page content or injects remote code.
    assert "fetch(" not in script
    assert "XMLHttpRequest" not in script
    assert "eval(" not in script
