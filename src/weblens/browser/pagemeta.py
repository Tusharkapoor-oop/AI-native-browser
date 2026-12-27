"""Read-only page artefacts derived from HTML: metadata, links, tables, forms.

These helpers are the read-side parity surface with dedicated browsing engines
(metadata, links, tree, forms, structured data, tables) without giving up the
WebLens boundaries:

* every function is a pure function of the HTML string and the document URL -
  no network, no clock, no driver, so all of it is unit-testable and identical
  across the Chromium, CDP, devtools and native engines;
* outputs are bounded (items and characters) so a hostile page cannot turn a
  metadata call into an unbounded payload;
* field values are never returned. Forms expose names, types and options only,
  and password-like fields are flagged ``secret`` using the same redaction
  vocabulary as observations;
* links are reduced to http(s) targets; ``javascript:`` and ``data:`` URLs are
  dropped rather than handed back as clickable-looking strings.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from functools import lru_cache
from typing import Any
from urllib.parse import urljoin, urlsplit

from cssselect import GenericTranslator, SelectorError
from lxml import etree  # type: ignore[attr-defined]
from lxml import html as lxml_html

from .redaction import is_secret_element

__all__ = [
    "extract_forms",
    "extract_jsonld",
    "extract_links",
    "extract_metadata",
    "extract_tables",
    "page_tree",
    "parse_document",
    "select_html",
    "tables_to_csv",
]

_MAX_HTML_CHARS = 4_000_000
_MAX_SELECTOR_CHARS = 300
_MAX_MICRODATA_VISITS = 600
_DROP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "canvas"})
_LANDMARK_TAGS = frozenset({"header", "nav", "main", "footer", "aside", "article", "section", "dialog"})
# Parsing one document is shared by every read-only view (metadata, links,
# tables, tree, forms, markdown, ...). Caching a few small parsed trees avoids
# re-parsing the same HTML for each view; callers treat the tree as read-only
# (nothing in this module mutates it), and large inputs bypass the cache so a
# multi-megabyte document cannot pin memory.
_PARSE_CACHE_MAX_CHARS = 1_000_000
_PARSE_CACHE_SIZE = 3


def _parse_document(sample: str) -> Any:
    try:
        return lxml_html.document_fromstring(sample)
    except (etree.ParserError, ValueError, TypeError):
        return None


@lru_cache(maxsize=_PARSE_CACHE_SIZE)
def _parse_document_cached(sample: str) -> Any:
    return _parse_document(sample)


def parse_document(html_text: str) -> Any:
    """Parse HTML into a shared, read-only lxml tree (or ``None``).

    Small documents are cached by exact HTML text: repeated read-only views of
    the same page (and the markdown renderer) reuse one parse. Never mutate the
    returned tree - it may be handed to another view.
    """
    if not isinstance(html_text, str):
        return None
    sample = html_text[:_MAX_HTML_CHARS]
    if not sample.strip():
        return None
    if len(sample) <= _PARSE_CACHE_MAX_CHARS:
        return _parse_document_cached(sample)
    return _parse_document(sample)


def _document(html_text: str) -> Any:
    """Parse HTML into an lxml tree, or ``None`` when there is nothing usable."""
    return parse_document(html_text)


def _clean(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


@lru_cache(maxsize=256)
def _css_to_xpath(raw: str) -> str:
    return str(GenericTranslator().css_to_xpath(raw))


def _compile_selector(selector: str) -> str:
    raw = str(selector or "").strip()
    if not raw:
        raise ValueError("selector must be a non-empty string")
    if len(raw) > _MAX_SELECTOR_CHARS:
        raise ValueError(f"selector exceeds {_MAX_SELECTOR_CHARS} characters")
    try:
        return _css_to_xpath(raw)
    except SelectorError as exc:
        raise ValueError(f"invalid CSS selector: {raw!r}") from exc


def _scope(doc: Any, selector: str | None) -> list[Any]:
    """Return the nodes selected by an optional CSS selector (document when omitted)."""
    if selector is None or not str(selector).strip():
        return [doc]
    xpath = _compile_selector(str(selector))
    try:
        found = [item for item in doc.xpath(xpath) if hasattr(item, "tag")]
    except Exception as exc:  # pragma: no cover - lxml raises many parser types
        raise ValueError(f"selector evaluation failed: {type(exc).__name__}") from exc
    return found


def _node_text(node: Any, limit: int) -> str:
    """Visible text of a node, skipping script/style subtrees."""
    if node is None:
        return ""
    parts: list[str] = []
    budget = limit * 4
    total = 0

    def walk(element: Any) -> None:
        nonlocal total
        if total > budget:
            return
        tag = str(element.tag or "").lower() if isinstance(element.tag, str) else ""
        if tag in _DROP_TEXT_TAGS:
            return
        if element.text:
            text = str(element.text)
            parts.append(text)
            total += len(text)
        for child in element:
            walk(child)
            if child.tail:
                tail = str(child.tail)
                parts.append(tail)
                total += len(tail)

    walk(node)
    return _clean(" ".join(parts), limit)


def _absolute(base_url: str, href: str) -> str:
    raw = str(href or "").strip()
    if not raw:
        return ""
    try:
        joined = urljoin(base_url or "", raw)
        parts = urlsplit(joined)
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    return joined


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _meta_map(doc: Any) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Return (named meta, OpenGraph, Twitter card) dictionaries, bounded."""
    named: dict[str, str] = {}
    og: dict[str, str] = {}
    twitter: dict[str, str] = {}
    for meta in doc.iter("meta"):
        content = _clean(meta.get("content"), 500)
        if not content:
            continue
        key = str(meta.get("name") or meta.get("property") or meta.get("itemprop") or "").strip().lower()
        if not key:
            continue
        if key.startswith("og:") and len(og) < 30:
            og[key[3:]] = content
        elif key.startswith("twitter:") and len(twitter) < 20:
            twitter[key[8:]] = content
        elif len(named) < 30 and key not in named:
            named[key] = content
    return named, og, twitter


def _microdata_value(element: Any) -> Any:
    tag = str(element.tag or "").lower() if isinstance(element.tag, str) else ""
    if tag == "meta":
        return _clean(element.get("content"), 300)
    if tag in {"a", "area", "link"}:
        return _clean(element.get("href"), 500)
    if tag in {"audio", "embed", "iframe", "img", "source", "track", "video"}:
        return _clean(element.get("src"), 500)
    if tag == "object":
        return _clean(element.get("data"), 500)
    if tag in {"data", "meter"}:
        return _clean(element.get("value"), 300)
    if tag == "time":
        return _clean(element.get("datetime") or _node_text(element, 300), 300)
    return _node_text(element, 300)


def _microdata_item(element: Any, depth: int, budget: list[int]) -> dict[str, Any] | None:
    if depth > 6 or budget[0] <= 0:
        return None
    budget[0] -= 1
    types = [item for item in str(element.get("itemtype") or "").split() if item][:10]
    item_id = _clean(element.get("itemid"), 500)
    properties: dict[str, list[Any]] = {}
    for node in element.iter():
        if node is element or budget[0] <= 0:
            continue
        raw_names = str(node.get("itemprop") or "").split()
        if not raw_names:
            continue
        # A descendant of a nested itemscope belongs to that nested item, not
        # this one, unless the nested element itself carries itemprop. Only
        # ancestors below ``element`` matter: itemscopes above it are handled
        # by the caller.
        owned_elsewhere = False
        for anc in node.iterancestors():
            if anc is element:
                break
            if anc.get("itemscope") is not None:
                owned_elsewhere = True
                break
        if owned_elsewhere:
            continue
        if node.get("itemscope") is not None:
            value: Any = _microdata_item(node, depth + 1, budget)
        else:
            value = _microdata_value(node)
        if value is None or value == "":
            continue
        for name in raw_names[:10]:
            bucket = properties.setdefault(name, [])
            if len(bucket) < 40:
                bucket.append(value)
                budget[0] -= 1
            if budget[0] <= 0:
                break
    result: dict[str, Any] = {"type": types, "properties": properties}
    if item_id:
        result["id"] = item_id
    return result


def extract_microdata(doc: Any, *, max_items: int = 20) -> list[dict[str, Any]]:
    """Top-level schema.org microdata items, bounded by depth and visit count."""
    items: list[dict[str, Any]] = []
    budget = [_MAX_MICRODATA_VISITS]
    for element in doc.iter():
        if len(items) >= max_items or budget[0] <= 0:
            break
        if element.get("itemscope") is None:
            continue
        if any(anc.get("itemscope") is not None for anc in element.iterancestors()):
            continue
        item = _microdata_item(element, 0, budget)
        if item is not None:
            items.append(item)
    return items


def _jsonld_items(html_text: str) -> list[Any]:
    return list(extract_jsonld(html_text, max_blocks=10, max_chars=4000).get("items") or [])


def _first_meta(named: dict[str, str], og: dict[str, str], *keys: str) -> str:
    for key in keys:
        for source in (named, og):
            value = source.get(key, "")
            if value:
                return value
    return ""


def extract_metadata(html_text: str, url: str = "") -> dict[str, Any]:
    """Title, description, canonical URL, social tags and basic page counts."""
    doc = _document(html_text)
    if doc is None:
        return {
            "url": url,
            "title": "",
            "description": "",
            "canonical": "",
            "favicon": "",
            "icons": [],
            "feeds": [],
            "lang": "",
            "charset": "",
            "robots": "",
            "viewport": "",
            "author": "",
            "published": "",
            "modified": "",
            "keywords": "",
            "og": {},
            "twitter": {},
            "alternates": [],
            "json_ld": [],
            "microdata": [],
            "headings": [],
            "counts": {},
        }
    named, og, twitter = _meta_map(doc)
    title_node = doc.find(".//title")
    title = _node_text(title_node, 300)
    canonical = ""
    favicon = ""
    icons: list[dict[str, str]] = []
    feeds: list[dict[str, str]] = []
    alternates: list[dict[str, str]] = []
    for link in doc.iter("link"):
        rel = str(link.get("rel") or "").strip().lower()
        rels = rel.split()
        href = _absolute(url, str(link.get("href") or ""))
        if not href:
            continue
        is_icon = any(part == "icon" or part.endswith("-icon") for part in rels)
        if "canonical" in rels and not canonical:
            canonical = href
        elif is_icon and len(icons) < 10:
            if not favicon:
                favicon = href
            icons.append(
                {
                    "href": href,
                    "type": _clean(link.get("type"), 80),
                    "sizes": _clean(link.get("sizes"), 40),
                    "rel": _clean(rel, 80),
                }
            )
        elif "alternate" in rels and len(alternates) < 10:
            mime = _clean(link.get("type"), 80).lower()
            record = {
                "href": href,
                "type": mime,
                "hreflang": _clean(link.get("hreflang"), 20),
                "title": _clean(link.get("title"), 120),
                "sizes": _clean(link.get("sizes"), 40),
            }
            alternates.append(record)
            if ("rss" in mime or "atom" in mime or "feed+json" in mime) and len(feeds) < 10:
                feeds.append({"href": href, "type": mime, "title": record["title"]})
    lang = _clean(doc.get("lang"), 40)
    charset = ""
    for meta in doc.iter("meta"):
        if meta.get("charset"):
            charset = _clean(meta.get("charset"), 40)
            break
    headings: list[dict[str, Any]] = []
    for tag in ("h1", "h2", "h3"):
        for node in doc.iter(tag):
            text = _node_text(node, 240)
            if text:
                headings.append({"level": int(tag[1]), "text": text})
            if len(headings) >= 60:
                break
    counts = {
        "links": sum(1 for _ in doc.iter("a")),
        "images": sum(1 for _ in doc.iter("img")),
        "forms": sum(1 for _ in doc.iter("form")),
        "inputs": sum(1 for _ in doc.iter("input", "select", "textarea")),
        "scripts": sum(1 for _ in doc.iter("script")),
        "stylesheets": sum(1 for _ in doc.iter("style", "link")),
    }
    json_ld = _jsonld_items(html_text)
    author = _first_meta(named, og, "author", "article:author")
    if not author:
        for item in json_ld:
            if isinstance(item, dict):
                raw_author = item.get("author")
                if isinstance(raw_author, dict):
                    author = _clean(raw_author.get("name"), 120)
                elif isinstance(raw_author, list) and raw_author:
                    first = raw_author[0]
                    author = _clean(first.get("name") if isinstance(first, dict) else first, 120)
                elif isinstance(raw_author, str):
                    author = _clean(raw_author, 120)
                if author:
                    break
    published = _first_meta(named, og, "article:published_time", "datepublished", "date", "pubdate", "publishdate")
    modified = _first_meta(named, og, "article:modified_time", "datemodified", "last-modified", "lastmod")
    if not published or not modified:
        for node in doc.xpath("//*[@itemprop='datePublished' or @itemprop='dateModified']")[:10]:
            name = str(node.get("itemprop") or "")
            value = _clean(node.get("datetime") or node.get("content") or _node_text(node, 80), 80)
            if not value:
                continue
            if name == "datePublished" and not published:
                published = value
            elif name == "dateModified" and not modified:
                modified = value
    return {
        "url": url,
        "title": title,
        "description": named.get("description", ""),
        "canonical": canonical,
        "favicon": favicon,
        "icons": icons,
        "feeds": feeds,
        "lang": lang,
        "charset": charset,
        "robots": named.get("robots", ""),
        "viewport": named.get("viewport", ""),
        "author": author,
        "published": published,
        "modified": modified,
        "keywords": named.get("keywords", ""),
        "og": og,
        "twitter": twitter,
        "alternates": alternates,
        "json_ld": json_ld,
        "microdata": extract_microdata(doc),
        "headings": headings,
        "counts": counts,
    }


def extract_links(html_text: str, url: str = "", *, limit: int = 100, selector: str | None = None) -> dict[str, Any]:
    """Outbound/inbound http(s) links in document order, de-duplicated by URL."""
    doc = _document(html_text)
    cap = max(1, min(int(limit or 100), 500))
    if doc is None:
        return {
            "url": url,
            "selector": selector or "",
            "links": [],
            "count": 0,
            "total_http_links": 0,
            "truncated": False,
        }
    roots = _scope(doc, selector)
    base_host = _host(url)
    seen: set[str] = set()
    # Map id -> proxy and keep the proxy alive: lxml frees a proxy as soon as
    # it is unreferenced and the next element can reuse the same memory
    # address, so the held reference is what makes ``is`` a valid identity
    # test. A dict makes the check O(1) instead of scanning a list per anchor.
    seen_nodes: dict[int, Any] = {}
    links: list[dict[str, Any]] = []
    truncated = False
    total = 0
    for root in roots:
        anchors = root.iter("a") if hasattr(root, "iter") else ()
        for anchor in anchors:
            key = id(anchor)
            if seen_nodes.get(key) is anchor:
                continue
            seen_nodes[key] = anchor
            href = _absolute(url, str(anchor.get("href") or ""))
            if not href:
                continue
            total += 1
            if href in seen:
                continue
            seen.add(href)
            if len(links) >= cap:
                truncated = True
                continue
            text = _node_text(anchor, 200) or _clean(anchor.get("title"), 200)
            if not text:
                img = anchor.find(".//img")
                if img is not None:
                    text = _clean(img.get("alt"), 200)
            target_host = _host(href)
            links.append(
                {
                    "text": text,
                    "href": href,
                    "rel": _clean(anchor.get("rel"), 80),
                    "internal": bool(base_host and target_host == base_host),
                }
            )
    return {
        "url": url,
        "selector": selector or "",
        "links": links,
        "count": len(links),
        "total_http_links": total,
        "truncated": truncated or len(links) < len(seen),
    }


def _expand_table_rows(
    raw_rows: list[list[dict[str, Any]]], *, max_cols: int
) -> tuple[list[list[dict[str, Any]]], bool]:
    """Expand colspan/rowspan into a rectangular-ish grid of cells.

    A rowspan repeats its value in following rows; a colspan pads the extra
    columns with empty strings, matching the documented table contract.
    """
    grid: list[list[dict[str, Any]]] = []
    active: dict[int, list[Any]] = {}
    cut = False

    def take_active(row_out: list[dict[str, Any]], col: int) -> int:
        while col in active and col < max_cols:
            remaining, cell = active[col]
            row_out.append({"text": cell["text"], "header": cell["header"]})
            if remaining <= 1:
                del active[col]
            else:
                active[col] = [remaining - 1, cell]
            col += 1
        return col

    for raw in raw_rows:
        row_out: list[dict[str, Any]] = []
        col = 0
        col = take_active(row_out, col)
        for cell in raw:
            if col >= max_cols:
                cut = True
                break
            colspan = cell["colspan"]
            rowspan = cell["rowspan"]
            for offset in range(colspan):
                if col >= max_cols:
                    cut = True
                    break
                text = cell["text"] if offset == 0 else ""
                row_out.append({"text": text, "header": cell["header"]})
                if rowspan > 1:
                    active[col] = [rowspan - 1, {"text": text, "header": cell["header"]}]
                col += 1
            col = take_active(row_out, col)
        col = take_active(row_out, col)
        if row_out:
            grid.append(row_out)
    # Any rowspan still active past the last explicit row is dropped; the
    # caller's row bound already caps expansion.
    return grid, cut


def extract_tables(
    html_text: str,
    *,
    max_tables: int = 20,
    max_rows: int = 200,
    selector: str | None = None,
) -> dict[str, Any]:
    """HTML tables as headers + rows of text cells, bounded in every dimension.

    ``role=presentation``/``role=none`` layout tables are skipped. Row spans
    repeat their value and column spans pad with empty cells. An optional CSS
    ``selector`` limits extraction to tables inside the first match.
    """
    doc = _document(html_text)
    if doc is None:
        return {"tables": [], "count": 0, "truncated": False, "selector": selector or ""}
    roots = _scope(doc, selector)
    tables: list[dict[str, Any]] = []
    truncated = False
    max_cols = 12
    # Keep the proxies alive and compare with ``is``; see extract_links above.
    seen_tables: dict[int, Any] = {}
    for root in roots:
        candidates = root.iter("table") if hasattr(root, "iter") else ()
        for table in candidates:
            table_key = id(table)
            if seen_tables.get(table_key) is table:
                continue
            seen_tables[table_key] = table
            role = str(table.get("role") or "").strip().lower()
            if role in {"presentation", "none"}:
                continue
            if len(tables) >= max_tables:
                truncated = True
                break
            caption_node = table.find(".//caption")
            caption = _node_text(caption_node, 200) or _clean(table.get("aria-label") or table.get("summary"), 200)
            raw_rows: list[list[dict[str, Any]]] = []
            for tr in table.iter("tr"):
                # Skip rows belonging to a nested table; they are reported with it.
                parent_table = next((anc for anc in tr.iterancestors("table")), None)
                if parent_table is not table:
                    continue
                cells: list[dict[str, Any]] = []
                for cell in tr:
                    tag = str(cell.tag or "").lower()
                    if tag not in {"td", "th"}:
                        continue
                    cells.append(
                        {
                            "text": _node_text(cell, 300),
                            "header": tag == "th",
                            "colspan": _span(cell.get("colspan")),
                            "rowspan": _span(cell.get("rowspan")),
                        }
                    )
                    if len(cells) > max_cols:
                        truncated = True
                        break
                if cells:
                    raw_rows.append(cells)
                if len(raw_rows) > max_rows + 1:
                    truncated = True
                    break
            if not raw_rows:
                continue
            grid, cut = _expand_table_rows(raw_rows, max_cols=max_cols)
            truncated = truncated or cut
            if not grid:
                continue
            headers: list[str] = []
            body = grid
            first = grid[0]
            first_has_header = any(cell["header"] for cell in first)
            if all(cell["header"] for cell in first) or (
                len(grid) > 1 and first_has_header and not any(cell["header"] for cell in grid[1])
            ):
                headers = [cell["text"] for cell in first]
                body = grid[1:]
            width = max((len(row) for row in body), default=len(headers))
            if headers:
                headers = headers + [""] * (width - len(headers))
            rows: list[list[str]] = []
            for row in body[:max_rows]:
                values = [cell["text"] for cell in row]
                rows.append(values + [""] * (width - len(values)))
            if len(body) > max_rows:
                truncated = True
            tables.append(
                {
                    "caption": caption,
                    "headers": headers,
                    "rows": rows,
                    "row_count": len(body),
                }
            )
        if len(tables) >= max_tables and truncated:
            break
    return {"tables": tables, "count": len(tables), "truncated": truncated, "selector": selector or ""}


def _csv_field(value: str) -> str:
    if any(ch in value for ch in [",", '"', "\r", "\n"]):
        return '"' + value.replace('"', '""') + '"'
    return value


def tables_to_csv(tables: list[dict[str, Any]], *, max_chars: int = 100_000) -> tuple[str, bool]:
    """Render extracted tables as CSV (comma, doubled quotes, CRLF).

    Multiple tables are separated by one empty line. Values are data: CSV
    quoting does not neutralise spreadsheet formulas.
    """
    cap = max(100, min(int(max_chars or 100_000), 1_000_000))
    out: list[str] = []
    size = 0
    truncated = False
    for table in tables:
        if not isinstance(table, dict):
            continue
        rows: list[list[str]] = []
        headers = table.get("headers") or []
        if isinstance(headers, list) and any(str(h) for h in headers):
            rows.append([str(h) for h in headers])
        for row in table.get("rows") or []:
            if isinstance(row, list):
                rows.append([str(cell) for cell in row])
        if not rows:
            continue
        if out:
            line = "\r\n"
            if size + len(line) > cap:
                truncated = True
                break
            out.append(line)
            size += len(line)
        for row in rows:
            line = ",".join(_csv_field(cell) for cell in row) + "\r\n"
            if size + len(line) > cap:
                truncated = True
                break
            out.append(line)
            size += len(line)
        if truncated:
            break
    return "".join(out), truncated


def select_html(html_text: str, selector: str, *, max_chars: int = 20000) -> dict[str, Any]:
    """Outer HTML of the first CSS match, bounded and challenge-independent."""
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not (200 <= max_chars <= 200_000):
        raise ValueError("max_chars must be an integer in 200..200000")
    doc = _document(html_text)
    if doc is None:
        return {
            "html": "",
            "chars": 0,
            "total_chars": 0,
            "truncated": False,
            "selector": selector,
            "warnings": ["empty_document"],
        }
    found = _scope(doc, selector)
    if not found:
        return {
            "html": "",
            "chars": 0,
            "total_chars": 0,
            "truncated": False,
            "selector": selector,
            "warnings": ["selector_not_found"],
        }
    rendered = lxml_html.tostring(found[0], encoding="unicode", method="html")
    if isinstance(rendered, bytes):  # pragma: no cover - lxml returns str with encoding=unicode
        rendered = rendered.decode("utf-8", errors="replace")
    text = str(rendered)
    total = len(text)
    truncated = total > max_chars
    if truncated:
        text = text[:max_chars]
    return {
        "html": text,
        "chars": len(text),
        "total_chars": total,
        "truncated": truncated,
        "selector": selector,
        "warnings": ["truncated"] if truncated else [],
    }


def _span(value: Any) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return 1
    return max(1, min(parsed, 50))


def extract_jsonld(html_text: str, *, max_blocks: int = 20, max_chars: int = 6000) -> dict[str, Any]:
    """Parse ``application/ld+json`` blocks into bounded JSON values."""
    doc = _document(html_text)
    if doc is None:
        return {"items": [], "count": 0, "invalid": 0, "truncated": False}
    items: list[Any] = []
    invalid = 0
    truncated = False
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        if len(items) >= max_blocks:
            truncated = True
            break
        raw = str(script.text or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            invalid += 1
            continue
        try:
            encoded = json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError):
            invalid += 1
            continue
        if len(encoded) > max_chars:
            items.append({"_truncated": True, "preview": encoded[:max_chars]})
            truncated = True
        else:
            items.append(data)
    return {"items": items, "count": len(items), "invalid": invalid, "truncated": truncated}


def extract_forms(html_text: str, url: str = "") -> dict[str, Any]:
    """Form structure (action, method, fields) without any field values."""
    doc = _document(html_text)
    if doc is None:
        return {"url": url, "forms": [], "count": 0, "truncated": False}
    labels: dict[str, str] = {}
    for label in doc.iter("label"):
        target = str(label.get("for") or "").strip()
        if target and target not in labels:
            labels[target] = _node_text(label, 120)
    forms: list[dict[str, Any]] = []
    truncated = False
    for form in doc.iter("form"):
        if len(forms) >= 20:
            truncated = True
            break
        fields: list[dict[str, Any]] = []
        for control in form.iter("input", "select", "textarea", "button"):
            tag = str(control.tag or "").lower()
            input_type = str(control.get("type") or "text").strip().lower() if tag == "input" else tag
            name = _clean(control.get("name"), 120)
            element_id = _clean(control.get("id"), 120)
            options: list[str] = []
            if tag == "select":
                for option in control.iter("option"):
                    text = _node_text(option, 120) or _clean(option.get("value"), 120)
                    if text:
                        options.append(text)
                    if len(options) >= 60:
                        truncated = True
                        break
            descriptor = {
                "name": name,
                "id": element_id,
                "input_type": input_type,
                "placeholder": _clean(control.get("placeholder"), 160),
                "autocomplete": _clean(control.get("autocomplete"), 60),
                "selector": f"#{element_id}" if element_id else (f'[name="{name}"]' if name else tag),
            }
            fields.append(
                {
                    "name": name,
                    "id": element_id,
                    "type": input_type or tag,
                    "label": labels.get(element_id, ""),
                    "placeholder": descriptor["placeholder"],
                    "required": control.get("required") is not None,
                    "disabled": control.get("disabled") is not None,
                    "secret": is_secret_element(descriptor),
                    "options": options,
                }
            )
            if len(fields) >= 80:
                truncated = True
                break
        action = _absolute(url, str(form.get("action") or "")) or url
        forms.append(
            {
                "action": action,
                "method": str(form.get("method") or "get").strip().upper() or "GET",
                "id": _clean(form.get("id"), 120),
                "name": _clean(form.get("name"), 120),
                "fields": fields,
            }
        )
    return {"url": url, "forms": forms, "count": len(forms), "truncated": truncated}


def page_tree(html_text: str, url: str = "", *, max_chars: int = 6000) -> dict[str, Any]:
    """Document outline: heading hierarchy, landmarks and structural counts."""
    doc = _document(html_text)
    cap = max(200, min(int(max_chars or 6000), 30000))
    if doc is None:
        return {
            "url": url,
            "title": "",
            "outline": [],
            "headings": [],
            "landmarks": [],
            "counts": {},
            "truncated": False,
        }
    title_node = doc.find(".//title")
    title = _node_text(title_node, 300)
    headings: list[dict[str, Any]] = []
    landmarks: list[dict[str, Any]] = []
    for node in doc.iter():
        tag = str(node.tag or "").lower() if isinstance(node.tag, str) else ""
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            text = _node_text(node, 200)
            if text and len(headings) < 200:
                headings.append({"level": int(tag[1]), "text": text})
        elif tag in _LANDMARK_TAGS and len(landmarks) < 60:
            label = _clean(node.get("aria-label") or node.get("role"), 120)
            landmarks.append(
                {
                    "tag": tag,
                    "role": label,
                    "id": _clean(node.get("id"), 80),
                    "text": _node_text(node, 120),
                }
            )
    lines: list[str] = []
    used = 0
    truncated = False
    for item in headings:
        line = ("  " * (int(item["level"]) - 1)) + f"h{item['level']}: {item['text']}"
        if used + len(line) + 1 > cap:
            truncated = True
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        for landmark in landmarks:
            line = f"[{landmark['tag']}{(' ' + landmark['role']) if landmark['role'] else ''}] {landmark['text']}"
            if used + len(line) + 1 > cap:
                truncated = True
                break
            lines.append(line)
            used += len(line) + 1
    counts = {
        "elements": sum(1 for _ in doc.iter()),
        "headings": len(headings),
        "landmarks": len(landmarks),
        "links": sum(1 for _ in _iter_tags(doc, "a")),
        "forms": sum(1 for _ in _iter_tags(doc, "form")),
        "tables": sum(1 for _ in _iter_tags(doc, "table")),
        "images": sum(1 for _ in _iter_tags(doc, "img")),
    }
    return {
        "url": url,
        "title": title,
        "outline": lines,
        "headings": headings,
        "landmarks": landmarks,
        "counts": counts,
        "truncated": truncated,
    }


def _iter_tags(doc: Any, tag: str) -> Iterable[Any]:
    return doc.iter(tag)
