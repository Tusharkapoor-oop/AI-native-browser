"""Tests for the browser ad/tracker content filter (no Chromium needed)."""

from __future__ import annotations

import gzip

from weblens.browser import adblock
from weblens.browser.adblock import (
    COSMETIC_CSS,
    DEFAULT_BLOCKED_DOMAINS,
    MAX_COSMETIC_CACHE,
    MAX_EXCEPTION_RULES,
    MAX_GENERIC_RULES,
    MAX_REGEX_RULES,
    MAX_RULES_PER_HOST,
    AdBlocker,
    bundled_snapshot,
    cosmetic_init_script,
    normalize_domain,
    parse_domain_list,
    parse_filter_list_paths,
    site_cosmetic_script,
    strip_cosmetic_styles,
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


def test_bundled_snapshot_metadata_is_shipped_with_attribution() -> None:
    meta = bundled_snapshot()
    assert meta.get("name") == "weblens-adblock-snapshot"
    assert "EasyList" in str(meta.get("attribution", ""))
    assert int(meta.get("counts", {}).get("hosts", 0)) > 50_000


def test_from_settings_loads_bundled_snapshot_and_can_disable_it(tmp_path) -> None:
    settings = Settings(cache_dir=tmp_path / "cache", cache_enabled=False)
    blocker = AdBlocker.from_settings(settings)
    assert blocker.bundled_host_count > 50_000
    # ml314.com is in the bundled snapshot, not the curated DEFAULT list.
    assert "ml314.com" not in DEFAULT_BLOCKED_DOMAINS
    assert blocker.blocks_url("https://cdn.ml314.com/taglw.js", resource_type="script") is True

    disabled = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        browser_adblock_bundled_lists=False,
    )
    bare = AdBlocker.from_settings(disabled)
    assert bare.bundled_host_count == 0
    assert bare.blocks_url("https://cdn.ml314.com/taglw.js", resource_type="script") is False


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


def test_strip_cosmetic_styles_removes_only_weblens_style_elements() -> None:
    page_style = "<style>.lead{color:#333}</style>"
    generic = '<style id="weblens-adblock-style">.ad,.banner{display:none!important;}\n</style>'
    site = "<style type='text/css' id='weblens-adblock-site-style'>.promo{display:none}</style>"
    html = f"<html><head>{page_style}{generic}{site}</head><body><p>kept</p></body></html>"
    cleaned = strip_cosmetic_styles(html)
    assert cleaned == f"<html><head>{page_style}</head><body><p>kept</p></body></html>"
    # Fast path: pages without an injected sheet come back untouched.
    assert strip_cosmetic_styles(html.replace("weblens-adblock", "other")) == html.replace("weblens-adblock", "other")
    assert strip_cosmetic_styles("") == ""


def test_parse_filter_list_paths_splits_quotes_and_semicolons() -> None:
    paths = parse_filter_list_paths('C:\\lists\\easylist.txt\n"other list.txt";third.txt,, C:\\lists\\easylist.txt ')
    assert paths == ("C:\\lists\\easylist.txt", "other list.txt", "third.txt")
    assert parse_filter_list_paths("") == ()


# --- filter-list network rules -------------------------------------------------


def _list_blocker(text: str, *, allowed: tuple[str, ...] = ()) -> AdBlocker:
    return AdBlocker(DEFAULT_BLOCKED_DOMAINS, allowed, filter_lists=(text,))


def test_filter_list_host_rule_blocks_domain_and_subdomains() -> None:
    blocker = _list_blocker("! EasyList-style list\n[Adblock Plus 2.0]\n||ads.example.test^\n")
    assert blocker.blocks_url("https://ads.example.test/ad.js") is True
    assert blocker.blocks_url("https://sub.ads.example.test/ad.js") is True
    assert blocker.blocks_url("https://notads.example.test/ad.js") is False
    assert blocker.blocks_host("ads.example.test") is True
    assert blocker.filter_list_rules >= 1


def test_filter_list_host_rule_with_path_only_blocks_matching_path() -> None:
    blocker = _list_blocker("||tracker.example.test/pixel.js\n")
    assert blocker.blocks_url("https://tracker.example.test/pixel.js?x=1") is True
    assert blocker.blocks_url("https://cdn.tracker.example.test/pixel.js") is True
    assert blocker.blocks_url("https://tracker.example.test/app.js") is False
    assert blocker.blocks_host("tracker.example.test") is False


def test_filter_list_exception_is_scoped_to_page_domain() -> None:
    blocker = _list_blocker("||ads.example.test^\n@@||ads.example.test^$domain=good.example\n")
    assert blocker.blocks_url("https://ads.example.test/a.js", page_url="https://evil.example/") is True
    assert blocker.blocks_url("https://ads.example.test/a.js", page_url="https://good.example/") is False
    assert blocker.blocks_url("https://ads.example.test/a.js", page_url="https://news.good.example/") is False


def test_allow_list_overrides_filter_list_rules() -> None:
    blocker = _list_blocker("||ads.example.test^\n", allowed=("ads.example.test",))
    assert blocker.blocks_url("https://ads.example.test/a.js") is False
    assert blocker.blocks_url("https://sub.ads.example.test/a.js") is False


def test_filter_list_resource_type_and_exclusion_options() -> None:
    blocker = _list_blocker("||cdn.example.test^$script\n||metrics.example.test^$~image\n")
    assert blocker.blocks_url("https://cdn.example.test/a.js", resource_type="script") is True
    assert blocker.blocks_url("https://cdn.example.test/a.js", resource_type="xhr") is False
    assert blocker.blocks_url("https://metrics.example.test/m.js", resource_type="fetch") is True
    assert blocker.blocks_url("https://metrics.example.test/m.png", resource_type="image") is False


def test_filter_list_third_party_and_first_party_options() -> None:
    blocker = _list_blocker("||metrics.example.test^$third-party\n||first.example.test^$first-party\n")
    assert blocker.blocks_url("https://metrics.example.test/a.js", page_url="https://news.example/") is True
    assert blocker.blocks_url("https://metrics.example.test/a.js", page_url="https://metrics.example.test/") is False
    assert blocker.blocks_url("https://first.example.test/a.js", page_url="https://first.example.test/page") is True
    assert blocker.blocks_url("https://first.example.test/a.js", page_url="https://other.example/") is False


def test_filter_list_domain_option_include_and_exclude() -> None:
    blocker = _list_blocker("||track.example.test^$domain=news.example|~sports.example\n")
    assert blocker.blocks_url("https://track.example.test/a.js", page_url="https://news.example/story") is True
    assert blocker.blocks_url("https://track.example.test/a.js", page_url="https://sports.example/story") is False
    assert blocker.blocks_url("https://track.example.test/a.js", page_url="https://unrelated.example/") is False


def test_filter_list_generic_patterns_and_regex_rules() -> None:
    blocker = _list_blocker(
        "-ad-banner.\n"
        "/banner/*.js\n"
        "/^https?:\\/\\/tracker\\.example\\.test\\/regex/\n"
        "|https://exact.example.test/start|\n"
    )
    assert blocker.blocks_url("https://cdn.example.test/x-ad-banner.js") is True
    assert blocker.blocks_url("https://cdn.example.test/ad-banner.js") is False
    assert blocker.blocks_url("https://cdn.example.test/banner/x.js") is True
    assert blocker.blocks_url("https://tracker.example.test/regex/click") is True
    assert blocker.blocks_url("https://exact.example.test/start") is True
    assert blocker.blocks_url("https://exact.example.test/start/more") is False
    assert blocker.blocks_url("https://cdn.example.test/app.js") is False


def test_filter_list_unknown_options_are_skipped_conservatively() -> None:
    blocker = _list_blocker(
        "||ads.example.test^$popup\n"
        "||tracker.example.test^$removeparam=utm_source\n"
        "||csp.example.test^$csp=script-src\n"
        "||safe.example.test^$important\n"
        "||safe.example.test^$script,third-party\n"
    )
    # Options that change semantics without a strict equivalent are dropped.
    assert blocker.blocks_url("https://ads.example.test/a.js", page_url="https://news.example/") is False
    assert blocker.blocks_url("https://tracker.example.test/a.js") is False
    assert blocker.blocks_url("https://csp.example.test/a.js") is False
    # Known options (including $important) still block.
    assert blocker.blocks_url("https://safe.example.test/a.js", resource_type="script") is True


def test_filter_list_ubo_alias_options_and_all_types() -> None:
    blocker = _list_blocker(
        "||xhr.example.test^$xhr\n"
        "||frame.example.test^$frame\n"
        "||doc.example.test^$doc\n"
        "||all.example.test^$all\n"
    )
    assert blocker.blocks_url("https://xhr.example.test/a", resource_type="xhr") is True
    assert blocker.blocks_url("https://xhr.example.test/a", resource_type="fetch") is True
    assert blocker.blocks_url("https://xhr.example.test/a", resource_type="image") is False
    assert blocker.blocks_url("https://frame.example.test/f", resource_type="document") is True
    assert blocker.blocks_url("https://frame.example.test/f", resource_type="image") is False
    assert blocker.blocks_url("https://doc.example.test/", resource_type="document") is True
    for resource_type in ("document", "script", "xhr", "image", "websocket", "other"):
        assert (
            blocker.blocks_url("https://all.example.test/a", resource_type=resource_type) is True
        ), resource_type


def test_filter_list_redirect_and_rewrite_block_rules_abort_strictly() -> None:
    blocker = _list_blocker(
        "||redirect.example.test^$redirect=noop.js\n"
        "||rewrite.example.test^$script,rewrite=abp-resource:blank-js\n"
        # A redirecting exception is not an allowlist entry; it is skipped, so
        # the matching block rule still applies.
        "||both.example.test^$redirect=noop.js\n"
        "@@||both.example.test^$redirect=noop.js\n"
    )
    assert blocker.blocks_url("https://redirect.example.test/a.js") is True
    assert blocker.blocks_url("https://rewrite.example.test/a.js", resource_type="script") is True
    assert blocker.blocks_url("https://rewrite.example.test/a.js", resource_type="image") is False
    assert blocker.blocks_url("https://both.example.test/a.js") is True
    assert blocker.match_url("https://redirect.example.test/a.js").source in {"host", "rule"}


def test_filter_list_badfilter_disables_exact_rule_before_or_after() -> None:
    blocker = _list_blocker(
        "||off.example.test^$script,third-party\n"
        "||off.example.test^$third-party,script,badfilter\n"
        "@@||off2.example.test^\n"
        "@@||off2.example.test^$badfilter\n"
        "||off3.example.test^$badfilter\n"
        "||off3.example.test^$script\n"
        "||keep.example.test^$script\n"
        "||keep.example.test^$image,badfilter\n"
    )
    assert (
        blocker.blocks_url(
            "https://off.example.test/a.js",
            resource_type="script",
            page_url="https://news.example/",
        )
        is False
    )
    assert blocker.match_url("https://off2.example.test/a.js", resource_type="script").source != "exception"
    assert blocker.blocks_url("https://off3.example.test/a.js", resource_type="script") is True
    # The image-only badfilter must not disable the unrelated script rule.
    assert blocker.blocks_url("https://keep.example.test/a.js", resource_type="script") is True


def test_filter_list_cosmetic_toggle_exceptions_are_site_scoped() -> None:
    blocker = _list_blocker(
        "##.generic-ad\n"
        "~other.test##.sitewide-ad\n"
        "site-gh.test##.site-ad\n"
        "site-eh.test##.site-ad\n"
        "site-sh.test##.site-ad\n"
        "@@||site-gh.test^$generichide\n"
        "@@||site-eh.test^$elemhide\n"
        "@@||site-sh.test^$specifichide\n"
        "@@||example.test^$generichide,domain=news.example.test\n"
    )
    assert blocker.cosmetic_exemptions("sub.site-gh.test") == {
        "generichide": True,
        "elemhide": False,
        "specifichide": False,
    }
    assert blocker.cosmetic_exemptions("site-eh.test")["elemhide"] is True
    assert blocker.cosmetic_exemptions("site-sh.test")["specifichide"] is True
    # The domain= qualifier scopes the exemption to that page domain only.
    assert blocker.cosmetic_exemptions("news.example.test")["generichide"] is True
    assert blocker.cosmetic_exemptions("example.test")["generichide"] is False

    # $generichide keeps site-specific hiding but drops generic selectors.
    gh_site = blocker.cosmetic_css_for("site-gh.test")
    assert ".site-ad{display:none!important;}" in gh_site
    assert ".sitewide-ad" not in gh_site
    # $elemhide turns off all cosmetic hiding for the site.
    assert blocker.cosmetic_css_for("site-eh.test") == ""
    # $specifichide drops domain-specific selectors but keeps generic ones.
    sh_site = blocker.cosmetic_css_for("site-sh.test")
    assert ".site-ad" not in sh_site
    assert ".sitewide-ad{display:none!important;}" in sh_site

    skip_hosts = [rule["host"] for rule in blocker.generic_cosmetic_skip_rules()]
    assert "site-gh.test" in skip_hosts
    assert "site-eh.test" in skip_hosts
    assert "site-sh.test" not in skip_hosts
    script = cosmetic_init_script(skip_rules=blocker.generic_cosmetic_skip_rules())
    assert "skipRules" in script
    assert "site-gh.test" in script
    assert "example.test" in script


def test_filter_list_genericblock_disables_only_generic_network_rules() -> None:
    blocker = _list_blocker(
        "/ads/banner.js\n"
        "/^https?:\\/\\/cdn\\.example\\.test\\/regex-tracker/\n"
        "||hostblock.example.test^\n"
        "||ads.example.test^/track.js\n"
        "||ads.example.test^$script\n"
        "||specific.example.test^$script,domain=site.example.test\n"
        "@@||site.example.test^$genericblock\n"
        "@@||news.example.test^$genericblock,domain=sub.news.example.test\n"
    )
    # Ordinary pages still get generic block, regex and hostname rules.
    assert blocker.blocks_url("https://cdn.example.test/ads/banner.js") is True
    assert blocker.blocks_url("https://cdn.example.test/regex-tracker/a") is True
    assert blocker.blocks_url("https://hostblock.example.test/x") is True
    # On a $genericblock site, generic rules (including hostname rules) are
    # disabled, whether generic patterns, regex or hostname buckets.
    assert (
        blocker.blocks_url(
            "https://cdn.example.test/ads/banner.js",
            resource_type="script",
            page_url="https://site.example.test/",
        )
        is False
    )
    assert (
        blocker.blocks_url(
            "https://cdn.example.test/regex-tracker/a",
            resource_type="script",
            page_url="https://site.example.test/",
        )
        is False
    )
    assert (
        blocker.blocks_url(
            "https://ads.example.test/track.js",
            resource_type="script",
            page_url="https://site.example.test/",
        )
        is False
    )
    assert (
        blocker.blocks_url(
            "https://hostblock.example.test/x",
            resource_type="script",
            page_url="https://site.example.test/",
        )
        is False
    )
    # ...but rules bound to the page with $domain= still block, and configured
    # block domains (not filter-list generic rules) remain in force.
    assert (
        blocker.blocks_url(
            "https://specific.example.test/a.js",
            resource_type="script",
            page_url="https://site.example.test/",
        )
        is True
    )
    assert (
        blocker.blocks_url(
            "https://specific.example.test/a.js",
            resource_type="script",
            page_url="https://other.example.test/",
        )
        is False
    )
    assert (
        blocker.blocks_url(
            "https://ad.doubleclick.net/ddm/ads",
            resource_type="script",
            page_url="https://site.example.test/",
        )
        is True
    )
    # A document request uses its own target host for $genericblock before the
    # page URL has been updated.
    assert (
        blocker.blocks_url(
            "https://site.example.test/ads/banner.js",
            resource_type="document",
            page_url="https://other.example.test/",
        )
        is False
    )
    assert (
        blocker.blocks_url(
            "https://other.example.test/ads/banner.js",
            resource_type="document",
            page_url="https://site.example.test/",
        )
        is False
    )
    assert (
        blocker.blocks_url(
            "https://other.example.test/ads/banner.js",
            resource_type="document",
        )
        is True
    )
    # Subdomains inherit the exception; $domain= narrows it to the listed page.
    assert blocker.generic_block_disabled("sub.site.example.test") is True
    assert blocker.generic_block_disabled("unrelated.example.test") is False
    assert blocker.generic_block_disabled("sub.news.example.test") is True
    assert blocker.generic_block_disabled("news.example.test") is False


def test_genericblock_disables_bundled_host_snapshot_for_matching_page() -> None:
    blocker = AdBlocker(
        filter_lists=("@@||site.example.test^$genericblock\n",),
        bundled_lists=True,
    )
    url = "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js"
    assert blocker.blocks_url(url, page_url="https://other.example.test/") is True
    assert blocker.blocks_url(url, page_url="https://site.example.test/") is False


def test_generic_rule_token_index_matches_rules_beyond_first_bucket() -> None:
    lines = [f"/unrelated-filler-{index}.js" for index in range(75)]
    lines.extend(["/banner/*.js", "/analytics.js", "/ad-slot/*"])
    blocker = _list_blocker("\n".join(lines))
    assert blocker._filter_generic_rule_count == 78
    assert blocker.blocks_url("https://cdn.example.test/banner/x.js") is True
    assert blocker.blocks_url("https://cdn.example.test/analytics.js") is True
    assert blocker.blocks_url("https://cdn.example.test/ad-slot/leaderboard") is True
    assert blocker.blocks_url("https://cdn.example.test/app.js") is False


def test_filter_list_important_block_beats_plain_exception_but_not_allow_list() -> None:
    blocker = _list_blocker("||ads.example.test^$important\n@@||ads.example.test^\n")
    result = blocker.match_url("https://ads.example.test/a.js")
    assert result.blocked is True
    assert result.source == "important-rule"
    assert "important" in result.rule

    allowed = _list_blocker(
        "||ads.example.test^$important\n@@||ads.example.test^\n",
        allowed=("ads.example.test",),
    )
    assert allowed.match_url("https://ads.example.test/a.js").blocked is False


def test_filter_list_important_exception_beats_important_block() -> None:
    blocker = _list_blocker("||ads.example.test^$important\n@@||ads.example.test^$important\n")
    assert blocker.blocks_url("https://ads.example.test/a.js") is False


def test_match_url_reports_source_rule_and_counters() -> None:
    blocker = AdBlocker(("doubleclick.net",), ("allowed.example",))
    hit = blocker.match_url("https://ad.doubleclick.net/x.js")
    assert hit.blocked is True
    assert hit.source == "host"
    assert hit.rule == "doubleclick.net"
    allowed = blocker.match_url("https://allowed.example/x.js")
    assert allowed.blocked is False
    assert allowed.source == "allow"
    miss = blocker.match_url("https://example.org/app.js")
    assert miss.blocked is False
    assert miss.source == "none"
    assert blocker.stats == {"checked": 3, "blocked": 1, "allowed": 2}


def test_filter_list_exception_rule_limit_is_bounded() -> None:
    lines = "\n".join(f"@@/exempt-{index}.js$script" for index in range(MAX_EXCEPTION_RULES + 5))
    blocker = _list_blocker(lines + "\n")
    assert any("exception rule limit" in warning for warning in blocker.warnings)


def test_filter_list_skips_comments_empty_and_malformed_lines() -> None:
    blocker = _list_blocker(
        "\n! comment\n[Adblock Plus 2.0]\n# hash comment\n@@\n/(/\n||\n||bad host^\n##\n||good.example.test^\n"
    )
    assert blocker.blocks_url("https://good.example.test/a.js") is True
    assert blocker.blocks_url("https://bad.example.test/a.js") is False


def test_from_settings_loads_local_filter_list_file(tmp_path) -> None:
    list_path = tmp_path / "filters.txt"
    list_path.write_text("||ads.example.test^\n", encoding="utf-8")
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        browser_adblock_filter_lists=str(list_path),
    )
    blocker = AdBlocker.from_settings(settings)
    assert blocker.blocks_url("https://ads.example.test/a.js") is True
    assert blocker.warnings == []


def test_filter_list_paths_accepts_bare_string(tmp_path) -> None:
    list_path = tmp_path / "filters.txt"
    list_path.write_text("||ads.example.test^\n", encoding="utf-8")
    blocker = AdBlocker(filter_list_paths=str(list_path), bundled_lists=False)
    assert blocker.filter_list_rules == 1
    assert blocker.blocks_url("https://ads.example.test/a.js") is True
    assert blocker.warnings == []


def test_missing_filter_list_emits_warning_but_keeps_builtins(tmp_path) -> None:
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        browser_adblock_filter_lists=str(tmp_path / "missing.txt"),
    )
    blocker = AdBlocker.from_settings(settings)
    assert any("filter list not found" in warning for warning in blocker.warnings)
    assert blocker.blocks_url("https://ad.doubleclick.net/a.js") is True


# --- filter-list cosmetic rules ------------------------------------------------


def test_generic_cosmetic_rules_are_parsed_and_exceptions_rescue() -> None:
    blocker = _list_blocker(
        "##.generic-ad\n"
        "#@#.rescued-generic\n"
        "##.ad{color:red}\n"
        "##+js(abort-on-property-read, ads)\n"
        "example.test#?#.extended-css\n"
    )
    css = blocker.generic_cosmetic_css()
    assert ".generic-ad{display:none!important;}" in css
    assert ".rescued-generic" not in css
    assert "color:red" not in css
    assert "abort-on-property-read" not in css
    assert "extended-css" not in css
    assert COSMETIC_CSS in css


def test_domain_cosmetic_rules_include_subdomains_and_exclusions() -> None:
    blocker = _list_blocker(
        "example.test##.site-ad\n"
        "example.test,~sports.example.test##.not-sports-ad\n"
        "news.example.test##.news-ad\n"
        "news.example.test#@#.site-ad\n"
    )
    plain = blocker.cosmetic_css_for("example.test")
    assert ".site-ad{display:none!important;}" in plain
    assert ".not-sports-ad{display:none!important;}" in plain
    assert ".news-ad" not in plain

    news = blocker.cosmetic_css_for("news.example.test")
    assert ".news-ad{display:none!important;}" in news
    assert ".site-ad{display:revert!important;}" in news
    assert ".site-ad{display:none!important;}" not in news
    assert ".not-sports-ad{display:none!important;}" in news

    sports = blocker.cosmetic_css_for("sports.example.test")
    assert ".not-sports-ad" not in sports


def test_domain_scoped_generic_exception_only_overrides_on_that_site() -> None:
    blocker = _list_blocker("##.generic-ad\nexample.test#@#.generic-ad\n")
    assert ".generic-ad{display:none!important;}" in blocker.generic_cosmetic_css()
    assert ".generic-ad{display:revert!important;}" in blocker.cosmetic_css_for("example.test")
    assert blocker.cosmetic_css_for("other.test") == ""


def test_site_cosmetic_script_uses_separate_style_tag() -> None:
    script = site_cosmetic_script(".site-ad{display:none!important;}")
    assert "weblens-adblock-site-style" in script
    assert ".site-ad" in script


def test_cosmetic_css_cache_is_bounded() -> None:
    blocker = AdBlocker(["ads.example.test"])
    for index in range(MAX_COSMETIC_CACHE + 25):
        blocker.cosmetic_css_for(f"h{index}.example.test")
    assert len(blocker._cosmetic_cache) <= MAX_COSMETIC_CACHE


def test_exclude_only_generic_cosmetic_rule_applies_per_site() -> None:
    blocker = _list_blocker("~example.test##.sitewide-ad\n")
    assert ".sitewide-ad" not in blocker.generic_cosmetic_css()
    other = blocker.cosmetic_css_for("other.test")
    assert ".sitewide-ad{display:none!important;}" in other
    assert ".sitewide-ad" not in blocker.cosmetic_css_for("example.test")
    assert ".sitewide-ad" not in blocker.cosmetic_css_for("sub.example.test")


def test_third_party_uses_shared_second_level_registries() -> None:
    korea = _list_blocker("||tracker.co.kr^$third-party\n")
    assert korea.blocks_url("https://tracker.co.kr/a.js", page_url="https://news.co.kr/") is True
    assert korea.blocks_url("https://tracker.co.kr/a.js", page_url="https://tracker.co.kr/") is False
    argentina = _list_blocker("||tracker.com.ar^$third-party\n")
    assert argentina.blocks_url("https://tracker.com.ar/a.js", page_url="https://news.com.ar/") is True
    # Unlisted registry under a two-letter ccTLD falls back to the same
    # heuristic so third-party is not collapsed onto the shared suffix.
    unknown = _list_blocker("||tracker.com.zz^$third-party\n")
    assert unknown.blocks_url("https://tracker.com.zz/a.js", page_url="https://news.com.zz/") is True
    assert unknown.blocks_url("https://tracker.com.zz/a.js", page_url="https://tracker.com.zz/") is False


def test_pathological_filter_regexes_are_rejected() -> None:
    blocker = _list_blocker("/.*.*.*Z/\n||bad.example.test^*a*b*c*d*e*f*g*h*z\n")
    assert blocker._block_regex_rules == []
    assert blocker.blocks_url("https://cdn.example.test/a") is False
    assert blocker.blocks_url("https://bad.example.test/a") is False


def test_blocks_host_respects_filter_list_exceptions() -> None:
    blocker = _list_blocker("||ads.example.test^\n@@||ads.example.test^\n")
    assert blocker.blocks_host("ads.example.test") is False
    assert blocker.blocks_url("https://ads.example.test/a.js") is False
    assert _list_blocker("||ads.example.test^\n").blocks_host("ads.example.test") is True


def test_filter_list_rules_counts_exception_rules() -> None:
    blocker = _list_blocker("@@example.com*banner\n")
    assert blocker.filter_list_rules == 1


def test_backtracking_regex_shapes_are_rejected_but_plain_groups_stay() -> None:
    blocker = _list_blocker("/(a|aa)+b/\n/(a?)+b/\n/(?:ad)+x/\n/ok-pattern/\n")
    sources = [rule.regex_source for rule in blocker._block_regex_rules]
    assert "(a|aa)+b" not in sources
    assert "(a?)+b" not in sources
    assert "(?:ad)+x" in sources
    assert "ok-pattern" in sources
    assert blocker.blocks_url("https://cdn.example.test/ok-pattern.js") is True
    ok_rule = next(rule for rule in blocker._block_regex_rules if rule.regex_source == "ok-pattern")
    assert ok_rule.token == "ok-pattern"


def test_filter_host_rules_per_host_is_bounded() -> None:
    lines = "\n".join(f"||busy.example.test/p{index}.js" for index in range(MAX_RULES_PER_HOST + 10))
    blocker = _list_blocker(lines + "\n||busy.example.test^\n")
    assert any("host rule limit" in warning for warning in blocker.warnings)
    assert len(blocker._block_host_rules["busy.example.test"]) == MAX_RULES_PER_HOST
    assert blocker.blocks_url("https://busy.example.test/other.js") is True


def test_parser_skips_generic_lines_once_pools_are_full_and_keeps_host_rules() -> None:
    regex_lines = [f"/re{index}/" for index in range(MAX_REGEX_RULES)]
    generic_lines = [f"/-ad-{index}.js" for index in range(MAX_GENERIC_RULES + 10)]
    text = "\n".join([*regex_lines, *generic_lines, "||late.example.test^"]) + "\n"
    blocker = _list_blocker(text)
    assert blocker._filter_generic_rule_count == MAX_GENERIC_RULES
    assert blocker.blocks_url("https://late.example.test/a.js") is True


def test_corrupt_bundled_gzip_degrades_gracefully(monkeypatch) -> None:
    payload = bytearray(gzip.compress(b"||ads.example.test^\n" * 200))
    payload[14] ^= 0xFF
    monkeypatch.setattr(adblock, "_bundled_resource_bytes", lambda name: bytes(payload))
    assert adblock._bundled_text("hosts.txt.gz") == ""
    adblock._bundled_snapshot.cache_clear()
    try:
        snapshot = adblock._bundled_snapshot()
        assert snapshot.hosts == frozenset()
    finally:
        adblock._bundled_snapshot.cache_clear()


def test_missing_bundled_snapshot_is_reported(monkeypatch) -> None:
    monkeypatch.setattr(adblock, "_bundled_resource_bytes", lambda name: None)
    adblock._bundled_snapshot.cache_clear()
    try:
        blocker = AdBlocker(bundled_lists=True)
        assert blocker.bundled_host_count == 0
        assert any("bundled adblock snapshot" in warning for warning in blocker.warnings)
    finally:
        adblock._bundled_snapshot.cache_clear()
