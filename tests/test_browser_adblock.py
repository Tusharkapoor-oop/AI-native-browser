"""Tests for the browser ad/tracker content filter (no Chromium needed)."""

from __future__ import annotations

from weblens.browser.adblock import (
    COSMETIC_CSS,
    DEFAULT_BLOCKED_DOMAINS,
    AdBlocker,
    cosmetic_init_script,
    normalize_domain,
    parse_domain_list,
)
from weblens.config import Settings


def test_normalize_domain_accepts_hosts_urls_and_wildcards() -> None:
    assert normalize_domain("Example.COM") == "example.com"
    assert normalize_domain("*.ads.example.com") == "ads.example.com"
    assert normalize_domain("https://Ads.Example.com:8443/path?q=1") == "ads.example.com"
    assert normalize_domain("ads.example.com:8080") == "ads.example.com"
    assert normalize_domain("ads.example.com.") == "ads.example.com"
    assert normalize_domain("") is None
    assert normalize_domain("   ") is None
    assert normalize_domain("not a domain") is None
    assert normalize_domain("https://") is None
    assert normalize_domain("bad..example.com") is None
    assert normalize_domain("[::1]") is None


def test_parse_domain_list_splits_dedupes_and_ignores_invalid_tokens() -> None:
    parsed = parse_domain_list("ads.example.test, TRACKER.example.test\n*.cdn-ads.test;bad_host")
    assert parsed == ("ads.example.test", "tracker.example.test", "cdn-ads.test")
    assert parse_domain_list("") == ()
    assert parse_domain_list(",, ;; \n") == ()


def test_builtin_list_blocks_known_ad_and_tracker_hosts() -> None:
    blocker = AdBlocker(DEFAULT_BLOCKED_DOMAINS)
    for url in (
        "https://ad.doubleclick.net/ddm/ads",
        "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js",
        "https://static.criteo.net/js/ld/ld.js",
        "https://www.googletagmanager.com/gtm.js?id=GTM-X",
        "https://connect.facebook.net/en_US/fbevents.js",
        "https://www.google-analytics.com/collect",
    ):
        assert blocker.blocks_url(url) is True, url


def test_suffix_match_respects_label_boundaries() -> None:
    blocker = AdBlocker(("doubleclick.net",))
    assert blocker.blocks_host("doubleclick.net") is True
    assert blocker.blocks_host("ad.doubleclick.net") is True
    assert blocker.blocks_host("DOUBLECLICK.NET.") is True
    assert blocker.blocks_host("notdoubleclick.net") is False
    assert blocker.blocks_host("doubleclick.net.evil.example") is False
    assert blocker.blocks_host("") is False


def test_allow_list_overrides_builtin_and_extra_domains() -> None:
    blocker = AdBlocker(("doubleclick.net", "ads.example.test"), ("doubleclick.net", "ads.example.test"))
    assert blocker.blocks_url("https://ad.doubleclick.net/x") is False
    assert blocker.blocks_url("https://ads.example.test/x") is False
    assert blocker.blocks_host("ad.doubleclick.net") is False
    assert blocker.blocks_host("tracker.example.test") is False


def test_allow_list_only_overrides_matching_domains() -> None:
    blocker = AdBlocker(("doubleclick.net", "ads.example.test"), ("doubleclick.net",))
    assert blocker.blocks_url("https://ads.example.test/x") is True
    assert blocker.blocks_url("https://notdoubleclick.net/x") is False


def test_blocks_url_ignores_non_http_and_invalid_shapes() -> None:
    blocker = AdBlocker(("doubleclick.net",))
    assert blocker.blocks_url("file:///etc/passwd") is False
    assert blocker.blocks_url("data:text/plain,hi") is False
    assert blocker.blocks_url("not a url") is False
    assert blocker.blocks_url("") is False
    assert blocker.blocks_url("https://[bad/x") is False


def test_from_settings_merges_defaults_and_extra_domains(tmp_path) -> None:
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        browser_adblock_extra_domains="ads.example.test,https://cdn.example.test/a.js",
        browser_adblock_allow_domains="doubleclick.net",
    )
    blocker = AdBlocker.from_settings(settings)
    assert blocker.blocks_url("https://ads.example.test/x") is True
    assert blocker.blocks_url("https://cdn.example.test/a.js") is True
    assert blocker.blocks_url("https://ad.doubleclick.net/x") is False
    assert blocker.blocks_url("https://pagead2.googlesyndication.com/x") is True


def test_from_settings_handles_missing_attributes() -> None:
    blocker = AdBlocker.from_settings(object())
    assert blocker.blocks_url("https://ad.doubleclick.net/x") is True


def test_cosmetic_css_is_conservative_and_ad_specific() -> None:
    assert ".adsbygoogle" in COSMETIC_CSS
    assert "[data-ad-slot]" in COSMETIC_CSS
    assert "doubleclick.net" in COSMETIC_CSS
    assert "[id*='ad']" not in COSMETIC_CSS


def test_cosmetic_init_script_embeds_style_id_and_css() -> None:
    script = cosmetic_init_script("custom-css")
    assert "weblens-adblock-style" in script
    assert "custom-css" in script
    assert "DOMContentLoaded" in script
    assert cosmetic_init_script() == cosmetic_init_script(COSMETIC_CSS)
