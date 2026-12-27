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
from typing import Any
from urllib.parse import urljoin, urlsplit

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
]

_MAX_HTML_CHARS = 4_000_000
_DROP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "canvas"})
_LANDMARK_TAGS = frozenset({"header", "nav", "main", "footer", "aside", "article", "section", "dialog"})


def _document(html_text: str) -> Any:
    """Parse HTML into an lxml tree, or ``None`` when there is nothing usable."""
    if not isinstance(html_text, str):
        return None
    sample = html_text[:_MAX_HTML_CHARS]
    if not sample.strip():
        return None
    try:
        return lxml_html.document_fromstring(sample)
    except (etree.ParserError, ValueError, TypeError):
        return None


def _clean(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _node_text(node: Any, limit: int) -> str:
    """Visible text of a node, skipping script/style subtrees."""
    if node is None:
        return ""
    parts: list[str] = []
    budget = limit * 4

    def walk(element: Any) -> None:
        if sum(len(part) for part in parts) > budget:
            return
        tag = str(element.tag or "").lower() if isinstance(element.tag, str) else ""
        if tag in _DROP_TEXT_TAGS:
            return
        if element.text:
            parts.append(str(element.text))
        for child in element:
            walk(child)
            if child.tail:
                parts.append(str(child.tail))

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


def extract_metadata(html_text: str, url: str = "") -> dict[str, Any]:
    """Title, description, canonical URL, social tags and basic page counts."""
    doc = _document(html_text)
    if doc is None:
        return {"url": url, "title": "", "headings": [], "og": {}, "twitter": {}, "counts": {}}
    named, og, twitter = _meta_map(doc)
    title_node = doc.find(".//title")
    title = _node_text(title_node, 300)
    canonical = ""
    favicon = ""
    alternates: list[dict[str, str]] = []
    for link in doc.iter("link"):
        rel = str(link.get("rel") or "").strip().lower()
        href = _absolute(url, str(link.get("href") or ""))
        if not href:
            continue
        if "canonical" in rel.split() and not canonical:
            canonical = href
        elif "icon" in rel.split() and not favicon:
            favicon = href
        elif "alternate" in rel.split() and len(alternates) < 10:
            alternates.append(
                {
                    "href": href,
                    "type": _clean(link.get("type"), 80),
                    "hreflang": _clean(link.get("hreflang"), 20),
                }
            )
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
    return {
        "url": url,
        "title": title,
        "description": named.get("description", ""),
        "canonical": canonical,
        "favicon": favicon,
        "lang": lang,
        "charset": charset,
        "robots": named.get("robots", ""),
        "viewport": named.get("viewport", ""),
        "author": named.get("author", ""),
        "keywords": named.get("keywords", ""),
        "og": og,
        "twitter": twitter,
        "alternates": alternates,
        "headings": headings,
        "counts": counts,
    }


def extract_links(html_text: str, url: str = "", *, limit: int = 100) -> dict[str, Any]:
    """Outbound/inbound http(s) links in document order, de-duplicated by URL."""
    doc = _document(html_text)
    cap = max(1, min(int(limit or 100), 500))
    if doc is None:
        return {"url": url, "links": [], "count": 0, "truncated": False}
    base_host = _host(url)
    seen: set[str] = set()
    links: list[dict[str, Any]] = []
    truncated = False
    total = 0
    for anchor in doc.iter("a"):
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
        "links": links,
        "count": len(links),
        "total_http_links": total,
        "truncated": truncated or len(links) < len(seen),
    }


def extract_tables(html_text: str, *, max_tables: int = 20, max_rows: int = 200) -> dict[str, Any]:
    """HTML tables as headers + rows of text cells, bounded in every dimension."""
    doc = _document(html_text)
    if doc is None:
        return {"tables": [], "count": 0, "truncated": False}
    tables: list[dict[str, Any]] = []
    truncated = False
    max_cols = 12
    for table in doc.iter("table"):
        if len(tables) >= max_tables:
            truncated = True
            break
        caption_node = table.find(".//caption")
        caption = _node_text(caption_node, 200) or _clean(
            table.get("aria-label") or table.get("summary"), 200
        )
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
        headers: list[str] = []
        body = raw_rows
        first = raw_rows[0]
        first_has_header = any(cell["header"] for cell in first)
        if all(cell["header"] for cell in first) or (
            len(raw_rows) > 1
            and first_has_header
            and not any(cell["header"] for cell in raw_rows[1])
        ):
            headers = [cell["text"] for cell in first]
            body = raw_rows[1:]
        rows: list[list[str]] = []
        for row in body[:max_rows]:
            rows.append([cell["text"] for cell in row])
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
    return {"tables": tables, "count": len(tables), "truncated": truncated}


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
            input_type = (
                str(control.get("type") or "text").strip().lower() if tag == "input" else tag
            )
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
