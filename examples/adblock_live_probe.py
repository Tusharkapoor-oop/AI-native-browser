"""Opt-in live probe for the browser ad/tracker filter.

This script visits public homepages once with real headless Chromium and reports
which requests matched the ad/tracker filter, whether the page loaded, and
whether a bot wall / CAPTCHA page was detected (with a best-effort vendor label
such as ``cloudflare``, ``recaptcha`` or ``hcaptcha``). It never clicks, logs
in, solves or bypasses a challenge, and it does not fetch filter lists over the
network: the package's bundled EasyList/EasyPrivacy snapshot is used by default,
and a local ``--filter-list`` path can be added on top.

Usage::

    WEBLENS_LIVE_BROWSER=1 \\
    PLAYWRIGHT_BROWSERS_PATH=<browser-cache> \\
    python examples/adblock_live_probe.py \\
        --json-out adblock-live-report.json

    python examples/adblock_live_probe.py \\
        --filter-list /path/to/easylist.txt \\
        --sites https://news.ycombinator.com/,https://www.bbc.com/

The probe is intentionally manual/opt-in: public sites change and may rate
limit, challenge or geo-redirect automated clients. Treat a single run as an
observation, not a deterministic CI test.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from weblens.browser.adblock import AdBlocker, bundled_snapshot
from weblens.browser.engine import BrowserEngine
from weblens.browser.redaction import redact_url
from weblens.config import Settings

DEFAULT_SITES: tuple[str, ...] = (
    "https://news.ycombinator.com/",
    "https://www.bbc.com/",
    "https://www.cnn.com/",
    "https://www.theverge.com/",
    "https://www.france24.com/en/",
    "https://www.spiegel.de/",
    "https://www.elpais.com/",
    "https://www.thehindu.com/",
    "https://www.abc.net.au/news",
    "https://www.aljazeera.com/",
    "https://www.reddit.com/",
    "https://www.indeed.com/",
)


@dataclass
class SiteResult:
    url: str
    status: str
    final_url: str = ""
    title: str = ""
    text_len: int = 0
    challenge: bool = False
    challenge_vendor: str = ""
    elapsed_s: float = 0.0
    requests_seen: int = 0
    requests_matched: int = 0
    matched_domains: list[str] = field(default_factory=list)
    blocked_samples: list[str] = field(default_factory=list)
    # Counters from the engine's own route handler: requests that reached the
    # ad/tracker filter and were actually aborted by it. Static subresources
    # (image/media/font/stylesheet) are aborted earlier by the engine's
    # subresource boundary and are not counted here.
    route_checked: int = 0
    route_blocked: int = 0
    route_sources: dict[str, int] = field(default_factory=dict)
    route_blocked_domains: list[str] = field(default_factory=list)
    error: str = ""


def _host(url: str) -> str:
    try:
        return str(urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _summarize_domains(urls: list[str], limit: int = 10) -> list[str]:
    counts: dict[str, int] = {}
    for url in urls:
        host = _host(url)
        if host:
            counts[host] = counts.get(host, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [f"{host} ({count})" for host, count in ranked[:limit]]


def _summarize_host_counts(hosts: dict[str, int], limit: int = 10) -> list[str]:
    ranked = sorted(hosts.items(), key=lambda item: (-item[1], item[0]))
    return [f"{host} ({count})" for host, count in ranked[:limit]]


def _maybe_blocked(blocker: Any, request_url: str, resource_type: str, page_url: str) -> bool:
    try:
        return bool(blocker.blocks_url(request_url, resource_type=resource_type, page_url=page_url))
    except Exception:
        return False


async def probe_site(settings: Settings, url: str, *, wait_ms: int, sample_limit: int) -> SiteResult:
    engine = BrowserEngine(settings)
    result = SiteResult(url=url, status="error")
    started = time.monotonic()
    requests: list[tuple[str, str]] = []
    try:
        page = await engine.new_page()

        def _on_request(request: Any) -> None:
            requests.append((str(request.url), str(request.resource_type or "other")))

        page.on("request", _on_request)
        try:
            await engine.navigate(page, url)
        except Exception as exc:  # policy block, timeout, DNS/proxy error
            result.elapsed_s = round(time.monotonic() - started, 3)
            result.error = f"{type(exc).__name__}: {exc}"[:500]
            if "Blocked" in type(exc).__name__ or "blocked" in str(exc).lower():
                result.status = "blocked_by_policy"
            else:
                result.status = "nav_error"
            return result

        if wait_ms > 0:
            try:
                await page.wait_for_timeout(wait_ms)
            except Exception:
                pass
        observation = await engine.observe(page, max_chars=2000)
        final_url = str(getattr(page, "url", "") or url)
        matched: list[str] = []
        if engine.adblocker is not None:
            for request_url, resource_type in requests:
                if _maybe_blocked(engine.adblocker, request_url, resource_type, final_url):
                    matched.append(request_url)

        metrics = (
            engine.adblock_metrics()
            if hasattr(engine, "adblock_metrics")
            else {"checked": 0, "blocked": 0, "sources": {}, "blocked_hosts": {}}
        )
        result.final_url = final_url
        result.title = str(observation.title or "")[:200]
        result.text_len = len(observation.text or "")
        result.challenge = bool(observation.challenge)
        result.challenge_vendor = str(getattr(observation, "challenge_vendor", "") or "")
        if result.challenge:
            result.status = "challenge_reported"
        elif not (observation.text or "").strip():
            result.status = "empty_page"
        else:
            result.status = "ok"
        result.requests_seen = len(requests)
        result.requests_matched = len(matched)
        result.matched_domains = _summarize_domains(matched)
        result.blocked_samples = [redact_url(item)[:300] for item in matched[:sample_limit]]
        result.route_checked = int(metrics.get("checked", 0))
        result.route_blocked = int(metrics.get("blocked", 0))
        result.route_sources = dict(metrics.get("sources", {}))
        result.route_blocked_domains = _summarize_host_counts(dict(metrics.get("blocked_hosts", {})))
        result.elapsed_s = round(time.monotonic() - started, 3)
        return result
    finally:
        await engine.close()


def _snapshot_summary() -> dict[str, Any]:
    meta = bundled_snapshot()
    if not meta:
        return {}
    return {
        "name": meta.get("name", ""),
        "generated_at": meta.get("generated_at", ""),
        "attribution": meta.get("attribution", ""),
        "licence": meta.get("licence", ""),
        "licence_url": meta.get("licence_url", ""),
        "counts": meta.get("counts", {}),
        "sources": [
            {
                "title": source.get("title", ""),
                "version": source.get("version", ""),
                "commit": source.get("commit", ""),
                "last_modified": source.get("last_modified", ""),
            }
            for source in meta.get("sources", [])
            if isinstance(source, dict)
        ],
    }


async def run_probe(
    sites: list[str],
    *,
    filter_list: str,
    bundled_lists: bool,
    timeout_s: float,
    temp_dir: str,
    wait_ms: int,
    delay_s: float,
    sample_limit: int,
) -> dict[str, Any]:
    overrides: dict[str, Any] = {
        "browser_timeout_s": timeout_s,
        "browser_adblock_bundled_lists": bundled_lists,
    }
    if temp_dir:
        overrides["browser_temp_dir"] = temp_dir
    if filter_list:
        overrides["browser_adblock_filter_lists"] = filter_list
    settings = Settings(**overrides)

    results: list[SiteResult] = []
    for index, url in enumerate(sites):
        if index and delay_s > 0:
            await asyncio.sleep(delay_s)
        result = await probe_site(settings, url, wait_ms=wait_ms, sample_limit=sample_limit)
        results.append(result)
        print(
            f"[{index + 1}/{len(sites)}] {result.status:18s} "
            f"{result.url} matched={result.requests_matched}/{result.requests_seen} "
            f"route_blocked={result.route_blocked} challenge={result.challenge}"
            + (f" vendor={result.challenge_vendor}" if result.challenge_vendor else "")
            + f" {result.elapsed_s}s"
            + (f" error={result.error[:120]}" if result.error else ""),
            flush=True,
        )

    probe_settings = Settings(**overrides)
    warnings: list[str] = []
    filter_rule_count = 0
    bundled_host_count = 0
    if probe_settings.browser_adblock_enabled:
        blocker = AdBlocker.from_settings(probe_settings)
        warnings = list(blocker.warnings)
        filter_rule_count = int(blocker.filter_list_rules)
        bundled_host_count = int(blocker.bundled_host_count)

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "adblock": {
            "enabled": bool(probe_settings.browser_adblock_enabled),
            "cosmetic": bool(probe_settings.browser_adblock_cosmetic),
            "bundled_lists": bundled_lists,
            "bundled_hosts": bundled_host_count,
            "filter_list": filter_list or "",
            "filter_list_rules_loaded": filter_rule_count,
            "filter_warnings": warnings,
            "snapshot": _snapshot_summary(),
        },
        "notes": [
            "CHALLENGE/CAPTCHA pages are detected and reported as challenge_reported "
            "with a best-effort challenge_vendor; this probe never solves or bypasses them.",
            "requests_matched counts attempted requests whose URL matches the ad/tracker "
            "filter, including static subresources the engine aborts at its boundary.",
            "route_blocked counts requests the engine's ad/tracker filter actually aborted "
            "(non-static requests that reached the filter).",
            "empty_page means the document produced no visible text (for example an "
            "unrendered shell or a consent/anti-bot stub); it is not counted as ok.",
            "No filter list is downloaded at runtime; the bundled snapshot is package data.",
        ],
        "sites": [asdict(item) for item in results],
        "summary": {
            "sites": len(results),
            "ok": sum(1 for item in results if item.status == "ok"),
            "empty_page": sum(1 for item in results if item.status == "empty_page"),
            "challenge_reported": sum(1 for item in results if item.status == "challenge_reported"),
            "nav_error": sum(1 for item in results if item.status == "nav_error"),
            "blocked_by_policy": sum(1 for item in results if item.status == "blocked_by_policy"),
            "requests_matched": sum(item.requests_matched for item in results),
            "route_blocked": sum(item.route_blocked for item in results),
            "challenge_vendors": sorted({item.challenge_vendor for item in results if item.challenge_vendor}),
        },
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Probe live public sites for ad/tracker filtering.")
    parser.add_argument("--sites", default="", help="Comma-separated public URLs (defaults to worldwide list)")
    parser.add_argument("--filter-list", default="", help="Optional local EasyList/uBO-style filter-list path")
    parser.add_argument(
        "--no-bundled-lists",
        action="store_true",
        help="Do not load the bundled EasyList/EasyPrivacy snapshot (curated defaults only)",
    )
    parser.add_argument("--timeout", type=float, default=25.0, help="Per-navigation timeout in seconds")
    parser.add_argument("--temp-dir", default="", help="Writable temp directory for Chromium (optional)")
    parser.add_argument("--wait-ms", type=int, default=1200, help="Extra observation wait after load")
    parser.add_argument("--delay", type=float, default=2.0, help="Delay between sites in seconds")
    parser.add_argument("--sample-limit", type=int, default=5, help="Matched URLs to keep per site")
    parser.add_argument("--json-out", default="", help="Write the full JSON report to this path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    sites = [s.strip() for s in args.sites.split(",") if s.strip()] if args.sites else list(DEFAULT_SITES)
    report = asyncio.run(
        run_probe(
            sites[:25],
            filter_list=args.filter_list,
            bundled_lists=not args.no_bundled_lists,
            timeout_s=max(5.0, min(float(args.timeout), 120.0)),
            temp_dir=args.temp_dir,
            wait_ms=max(0, min(int(args.wait_ms), 10_000)),
            delay_s=max(0.0, min(float(args.delay), 30.0)),
            sample_limit=max(0, min(int(args.sample_limit), 50)),
        )
    )
    summary = report["summary"]
    print(
        f"\nSummary: sites={summary['sites']} ok={summary['ok']} "
        f"empty_page={summary['empty_page']} "
        f"challenge_reported={summary['challenge_reported']} "
        f"nav_error={summary['nav_error']} blocked_by_policy={summary['blocked_by_policy']} "
        f"requests_matched={summary['requests_matched']} route_blocked={summary['route_blocked']}"
    )
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Report written: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
