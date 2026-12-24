"""Build the bundled ad-block snapshot from local EasyList/EasyPrivacy files.

The browser never downloads filter lists at runtime. Maintainers run this
offline with locally saved copies and commit the generated data files:

    python benchmarks/build_adblock_snapshot.py \\
        --easy-list easylist.txt --easy-privacy easyprivacy.txt \\
        --out src/weblens/data/adblock

Outputs (all deterministic, gzip mtime=0):
  hosts.txt.gz            pure ``||host^`` block hosts
  cosmetic_generic.txt.gz ``##selector`` / ``#@#selector`` lines
  cosmetic_domain.txt.gz  ``domain##selector`` / ``domain#@#selector`` lines
  snapshot.json           provenance metadata and file hashes
  NOTICE.md               attribution and data licence
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import time
from pathlib import Path

from weblens.browser.adblock import _valid_selector, normalize_domain

HOST_RULE_RE = re.compile(r"^\|\|([A-Za-z0-9._-]+)\^$")
COSMETIC_MARKERS = ("##", "#@#", "#?#", "#$#", "#%#", "#@?#", "#@$#", "#@%#")
EXTENDED_SELECTOR_MARKERS = (
    ":has(",
    ":has-text",
    ":xpath",
    ":style",
    ":remove",
    ":upward",
    ":watch-attr",
    ":matches-css",
    ":nth-ancestor",
    ":min-text-length",
    ":contains(",
    "::before",
    "::after",
)
SELECTOR_START_RE = re.compile(r"^(?:[.#\[]|[a-z][a-z0-9]*(?=[.#\[]))")
SELECTOR_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _.#[]=\"'*^$~|>+(),:-")
MAX_BUNDLED_SELECTOR = 200

EASYLIST_URL = "https://easylist.to/easylist/easylist.txt"
EASYPRIVACY_URL = "https://easylist.to/easylist/easyprivacy.txt"
LICENCE_URL = "https://easylist.to/pages/licence.html"
ATTRIBUTION = "The EasyList authors (https://easylist.to/)"


def _safe_selector(raw: str) -> str | None:
    selector = _valid_selector(raw)
    if selector is None or len(selector) > MAX_BUNDLED_SELECTOR:
        return None
    if not SELECTOR_START_RE.match(selector):
        return None
    if any(char not in SELECTOR_CHARS for char in selector):
        return None
    lowered = selector.lower()
    if any(marker in lowered for marker in EXTENDED_SELECTOR_MARKERS):
        return None
    return selector


def _clean_domain(raw: str) -> str | None:
    token = raw.strip()
    if not token or token.startswith("|") or "*" in token:
        return None
    return normalize_domain(token)


def _metadata(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in text.splitlines()[:40]:
        if not line.startswith("!"):
            continue
        body = line[1:].strip()
        if ":" not in body:
            continue
        key, value = body.split(":", 1)
        key = key.strip().lower()
        if key in {"title", "version", "commit", "last modified", "expires", "homepage"}:
            found[key.replace(" ", "_")] = value.strip()
    return found


def parse_lists(easy_list: str, easy_privacy: str) -> dict[str, object]:
    hosts: set[str] = set()
    generic: set[str] = set()
    domain_rules: set[str] = set()
    sources: list[dict[str, str]] = []
    for title, text, url in (
        ("EasyList", easy_list, EASYLIST_URL),
        ("EasyPrivacy", easy_privacy, EASYPRIVACY_URL),
    ):
        meta = _metadata(text)
        sources.append(
            {
                "title": meta.get("title", title),
                "version": meta.get("version", ""),
                "commit": meta.get("commit", ""),
                "last_modified": meta.get("last_modified", ""),
                "url": url,
            }
        )
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line[0] in "![":
                continue
            if any(marker in line for marker in COSMETIC_MARKERS):
                if any(marker in line for marker in ("#?#", "#$#", "#%#", "#@?#", "#@$#", "#@%#")):
                    continue
                _parse_cosmetic(line, generic, domain_rules)
                continue
            if line.startswith("#") or line.startswith("@@"):
                continue
            match = HOST_RULE_RE.match(line)
            if match:
                host = normalize_domain(match.group(1))
                if host and "." in host:
                    hosts.add(host)
    return {
        "hosts": hosts,
        "generic": generic,
        "domain_rules": domain_rules,
        "sources": sources,
    }


def _parse_cosmetic(line: str, generic: set[str], domain_rules: set[str]) -> None:
    exception = "#@#" in line
    separator = "#@#" if exception else "##"
    if separator not in line:
        return
    domain_part, selector_part = line.split(separator, 1)
    selector = _safe_selector(selector_part)
    if selector is None:
        return
    positives: list[str] = []
    negatives: list[str] = []
    for raw_domain in domain_part.split(","):
        token = raw_domain.strip()
        if not token:
            continue
        negated = token.startswith("~")
        domain = _clean_domain(token[1:] if negated else token)
        if domain is None:
            continue
        (negatives if negated else positives).append(domain)
    positives = list(dict.fromkeys(positives))
    negatives = list(dict.fromkeys(negatives))
    if exception:
        for domain in positives:
            domain_rules.add(f"{domain}#@#{selector}")
        if not positives:
            generic.add(f"#@#{selector}")
        return
    if positives:
        for domain in positives:
            domain_rules.add(f"{domain}##{selector}")
        for domain in negatives:
            domain_rules.add(f"{domain}#@#{selector}")
        return
    generic.add(f"##{selector}")
    for domain in negatives:
        domain_rules.add(f"{domain}#@#{selector}")


def _write_gz(path: Path, lines: list[str]) -> tuple[str, int]:
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    with path.open("wb") as fh, gzip.GzipFile(filename="", mode="wb", fileobj=fh, mtime=0, compresslevel=9) as gz:
        gz.write(payload)
    return hashlib.sha256(payload).hexdigest(), len(payload)


def _header(title: str, sources: list[dict[str, str]], generated_at: str) -> list[str]:
    lines = [
        f"! Title: {title}",
        f"! Generated: {generated_at}",
        f"! Attribution: {ATTRIBUTION}",
        f"! Licence: GPL-3.0-or-later OR CC-BY-SA-3.0-or-later ({LICENCE_URL})",
        "! Derived data: filtered subset of the sources below; see NOTICE.md.",
    ]
    for source in sources:
        lines.append(f"! Source: {source['title']} version {source['version']} commit {source['commit']}")
    return lines


def build(easy_list_text: str, easy_privacy_text: str, out_dir: Path, *, generated_at: str) -> dict[str, object]:
    parsed = parse_lists(easy_list_text, easy_privacy_text)
    hosts = sorted(parsed["hosts"])  # type: ignore[arg-type]
    generic = sorted(parsed["generic"])  # type: ignore[arg-type]
    domain_rules = sorted(parsed["domain_rules"])  # type: ignore[arg-type]
    sources = parsed["sources"]  # type: ignore[assignment]
    out_dir.mkdir(parents=True, exist_ok=True)

    generic_selectors = [line for line in generic if not line.startswith("#@#")]
    generic_exceptions = [line for line in generic if line.startswith("#@#")]

    counts: dict[str, int] = {
        "hosts": len(hosts),
        "cosmetic_generic": len(generic_selectors),
        "cosmetic_generic_exceptions": len(generic_exceptions),
        "cosmetic_domain": len(domain_rules),
    }
    files: dict[str, dict[str, object]] = {}
    for filename, payload in (
        (
            "hosts.txt.gz",
            _header("WebLens bundled ad/tracker host rules", sources, generated_at) + hosts,
        ),
        (
            "cosmetic_generic.txt.gz",
            _header("WebLens bundled generic cosmetic selectors", sources, generated_at)
            + generic_selectors
            + generic_exceptions,
        ),
        (
            "cosmetic_domain.txt.gz",
            _header("WebLens bundled domain cosmetic selectors", sources, generated_at) + domain_rules,
        ),
    ):
        digest, size = _write_gz(out_dir / filename, payload)
        files[filename] = {
            "sha256": digest,
            "uncompressed_bytes": size,
            "compressed_bytes": (out_dir / filename).stat().st_size,
        }

    snapshot: dict[str, object] = {
        "name": "weblens-adblock-snapshot",
        "generated_at": generated_at,
        "attribution": ATTRIBUTION,
        "licence": "GPL-3.0-or-later OR CC-BY-SA-3.0-or-later",
        "licence_url": LICENCE_URL,
        "derivation": (
            "Extracted pure `||host^` network block rules and a conservative, "
            "sanitized subset of cosmetic selectors (class/id/attribute scoped; "
            "extended CSS, scriptlets and procedural filters removed)."
        ),
        "sources": sources,
        "counts": counts,
        "files": files,
    }
    (out_dir / "snapshot.json").write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    notice = _notice(snapshot)
    (out_dir / "NOTICE.md").write_text(notice, encoding="utf-8", newline="\n")
    return snapshot


def _notice(snapshot: dict[str, object]) -> str:
    sources = snapshot["sources"]
    source_lines = "\n".join(
        f"- {source['title']} — version {source['version']}, commit {source['commit']}, "
        f"{source['last_modified']} ({source['url']})"
        for source in sources  # type: ignore[union-attr]
    )
    counts = snapshot["counts"]
    return f"""# Bundled ad-block snapshot

The compressed data files in this directory are a derived snapshot of the
EasyList and EasyPrivacy filter lists:

{source_lines}

- Snapshot generated: {snapshot["generated_at"]}
- Attribution: {ATTRIBUTION}
- Data licence: dual-licensed under GPL-3.0-or-later and CC BY-SA 3.0 Unported
  (or later). See {LICENCE_URL}.
- Derivation: {snapshot["derivation"]}
- Counts: {counts["hosts"]} host rules, {counts["cosmetic_generic"]} generic cosmetic
  selectors, {counts["cosmetic_generic_exceptions"]} generic cosmetic exceptions,
  {counts["cosmetic_domain"]} domain cosmetic rules.

The data files (hosts.txt.gz, cosmetic_generic.txt.gz, cosmetic_domain.txt.gz)
are licensed under CC BY-SA 3.0 Unported (or GPL-3.0-or-later at your option).
The rest of the WebLens package is MIT-licensed. The browser reads these files
from the installed package only and never downloads filter lists at runtime.
Refresh the snapshot by running `benchmarks/build_adblock_snapshot.py` against
local copies of the lists and committing the regenerated files.
"""


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--easy-list", required=True, help="Path to a local EasyList text file")
    parser.add_argument("--easy-privacy", required=True, help="Path to a local EasyPrivacy text file")
    parser.add_argument("--out", required=True, help="Output directory (src/weblens/data/adblock)")
    parser.add_argument("--generated-at", default="", help="Override generated_at (UTC ISO-8601)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    generated_at = args.generated_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    snapshot = build(
        Path(args.easy_list).read_text(encoding="utf-8", errors="replace"),
        Path(args.easy_privacy).read_text(encoding="utf-8", errors="replace"),
        Path(args.out),
        generated_at=generated_at,
    )
    print(json.dumps(snapshot["counts"], indent=2))
    print(json.dumps(snapshot["files"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
