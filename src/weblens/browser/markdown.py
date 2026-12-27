"""Deterministic HTML-to-Markdown rendering for governed page reads.

The browser runtime can return raw HTML, text and structured document views;
this module adds the read-only Markdown view used by ``browser_markdown`` and
``weblens page --view markdown``. It is a pure function of the HTML string and
the document URL:

* no network, no clock, no driver and no script execution;
* hidden nodes (``hidden``, ``aria-hidden="true"``, inline
  ``display:none``/``visibility:hidden``) are skipped;
* links and images are resolved against the page URL and only http(s) targets
  survive - ``javascript:`` and ``data:`` destinations are dropped;
* optional CSS ``selector`` scoping and heuristic ``main_only`` reduction make
  it useful on real pages without an LLM;
* output is bounded and reports truncation honestly.

It is not a browser renderer: a static page with scripts that build the body
at runtime yields whatever the engine's HTML contains. Live engines
(``chromium``, ``cdp``, ``devtools``) return their rendered DOM; ``native``
returns the server HTML and warns via the normal ``static_shell`` route.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any
from urllib.parse import urljoin, urlsplit

from cssselect import GenericTranslator, SelectorError

from .pagemeta import parse_document

MAX_HTML_CHARS = 4_000_000
MAX_OUTPUT_CHARS = 20_000
MAX_SELECTOR_CHARS = 300
_MAX_MAIN_ELEMENTS = 4_000
_MAX_TABLE_COLS = 12

_DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "canvas",
        "iframe",
        "object",
        "embed",
        "head",
        "link",
        "meta",
        "map",
        "audio",
        "video",
        "source",
        "track",
    }
)
_HEADING_TAGS = {f"h{level}": level for level in range(1, 7)}
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "header",
        "hgroup",
        "hr",
        "html",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "ul",
        *_HEADING_TAGS,
    }
)
_POSITIVE_HINT = re.compile(r"(?:^|[\s_-])(article|content|entry|main|post|story|markdown|prose)(?:$|[\s_-])")
_NEGATIVE_HINT = re.compile(
    r"(?:^|[\s_-])(ad|ads|advert|banner|breadcrumb|comment|footer|menu|nav|promo|related|share|sidebar|social|sponsor)(?:$|[\s_-])"
)
_LANGUAGE = re.compile(r"(?:^|\s)(?:language|lang)-([A-Za-z0-9_+#.-]{1,20})(?:\s|$)")
_WS = re.compile(r"[ \t\r\n\f\v]+")


class MarkdownError(ValueError):
    """Raised when Markdown options are invalid (bad selector, bounds)."""


def _document(html_text: str) -> Any:
    # Shares the parsed-document LRU with the other read-only page views.
    return parse_document(html_text)


@lru_cache(maxsize=256)
def _css_to_xpath(raw: str) -> str:
    return str(GenericTranslator().css_to_xpath(raw))


def _compile_selector(selector: str) -> str:
    raw = str(selector or "").strip()
    if not raw:
        raise MarkdownError("selector must be a non-empty string")
    if len(raw) > MAX_SELECTOR_CHARS:
        raise MarkdownError(f"selector exceeds {MAX_SELECTOR_CHARS} characters")
    try:
        return _css_to_xpath(raw)
    except SelectorError as exc:
        raise MarkdownError(f"invalid CSS selector: {raw!r}") from exc


def _is_hidden(element: Any) -> bool:
    if element.get("hidden") is not None:
        return True
    if str(element.get("aria-hidden") or "").strip().lower() == "true":
        return True
    style = str(element.get("style") or "").replace(" ", "").lower()
    return "display:none" in style or "visibility:hidden" in style


def _tag(node: Any) -> str:
    return str(node.tag or "").lower() if isinstance(node.tag, str) else ""


def _absolute(base_url: str, href: str, *, allow_mailto: bool = False) -> str:
    raw = str(href or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:", "file:")):
        return ""
    if allow_mailto and lower.startswith("mailto:"):
        return raw
    try:
        joined = urljoin(base_url or "", raw)
        parts = urlsplit(joined)
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    return joined


def _clean(value: Any) -> str:
    return _WS.sub(" ", str(value or ""))


def _escape_link_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _escape_cell(text: str) -> str:
    return _WS.sub(" ", text).strip().replace("|", "\\|")


def _visible_text(node: Any, limit: int = 300_000) -> str:
    parts: list[str] = []
    total = 0

    def walk(element: Any) -> None:
        nonlocal total
        if total >= limit:
            return
        tag = _tag(element)
        if tag in _DROP_TAGS or _is_hidden(element):
            return
        if element.text:
            chunk = _clean(element.text)
            parts.append(chunk)
            total += len(chunk)
        for child in element:
            walk(child)
            if child.tail:
                chunk = _clean(child.tail)
                parts.append(chunk)
                total += len(chunk)

    walk(node)
    return _WS.sub(" ", " ".join(parts)).strip()[:limit]


def _inline(node: Any, base_url: str, *, links: bool, images: bool) -> str:
    tag = _tag(node)
    if tag in _DROP_TAGS or _is_hidden(node):
        return ""
    if tag == "br":
        return "\n"
    if tag == "a":
        inner = _inline_children(node, base_url, links=links, images=images).strip()
        href = _absolute(base_url, str(node.get("href") or ""), allow_mailto=True)
        if links and href and inner:
            return f"[{_escape_link_text(inner)}]({href})"
        return inner
    if tag == "img":
        if not images:
            return ""
        src = _absolute(base_url, str(node.get("src") or ""))
        if not src:
            return ""
        alt = _clean(node.get("alt")).strip()
        return f"![{_escape_link_text(alt)}]({src})"
    inner = _inline_children(node, base_url, links=links, images=images)
    if not inner.strip():
        return ""
    if tag in {"strong", "b"}:
        return f"**{inner.strip()}**"
    if tag in {"em", "i"}:
        return f"*{inner.strip()}*"
    if tag in {"del", "s", "strike"}:
        return f"~~{inner.strip()}~~"
    if tag == "code":
        text = inner.strip().replace("`", "\\`")
        return f"`{text}`" if text else ""
    if tag == "input":
        kind = str(node.get("type") or "").strip().lower()
        if kind == "checkbox":
            return "[x] " if node.get("checked") is not None else "[ ] "
    return inner


def _inline_children(node: Any, base_url: str, *, links: bool, images: bool) -> str:
    parts: list[str] = []
    if node.text:
        parts.append(_clean(node.text))
    for child in node:
        parts.append(_inline(child, base_url, links=links, images=images))
        if child.tail:
            parts.append(_clean(child.tail))
    return "".join(parts)


def _render_table(node: Any, base_url: str, *, links: bool, images: bool) -> str:
    rows: list[list[str]] = []
    header_flags: list[bool] = []
    for tr in node.iter("tr"):
        parent_table = next((anc for anc in tr.iterancestors("table")), None)
        if parent_table is not node:
            continue
        cells: list[str] = []
        header = False
        for cell in tr:
            cell_tag = _tag(cell)
            if cell_tag not in {"td", "th"}:
                continue
            header = header or cell_tag == "th"
            cells.append(_escape_cell(_inline_children(cell, base_url, links=links, images=images)))
            if len(cells) >= _MAX_TABLE_COLS:
                break
        if cells:
            rows.append(cells)
            header_flags.append(header)
        if len(rows) >= 200:
            break
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    lines = ["| " + " | ".join(padded[0]) + " |"]
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _render_list(node: Any, base_url: str, *, links: bool, images: bool, depth: int = 0) -> list[str]:
    ordered = _tag(node) == "ol"
    lines: list[str] = []
    indent = "  " * depth
    index = 1
    try:
        index = int(str(node.get("start") or "1").strip())
    except ValueError:
        index = 1
    for item in node:
        if _tag(item) != "li" or _is_hidden(item):
            continue
        text_parts: list[str] = []
        nested: list[Any] = []
        if item.text:
            text_parts.append(_clean(item.text))
        for child in item:
            child_tag = _tag(child)
            if child_tag in {"ul", "ol"}:
                nested.append(child)
            elif child_tag not in _DROP_TAGS and not _is_hidden(child):
                if child_tag in _BLOCK_TAGS:
                    text_parts.append(" " + _inline_children(child, base_url, links=links, images=images) + " ")
                else:
                    text_parts.append(_inline(child, base_url, links=links, images=images))
            if child.tail:
                text_parts.append(_clean(child.tail))
        marker = f"{index}. " if ordered else "- "
        text = _WS.sub(" ", "".join(text_parts)).strip()
        if text:
            lines.append(indent + marker + text)
        else:
            lines.append(indent + marker.rstrip())
        for child_list in nested:
            lines.extend(_render_list(child_list, base_url, links=links, images=images, depth=depth + 1))
        index += 1
    return lines


def _render_block(node: Any, base_url: str, *, links: bool, images: bool, out: list[str]) -> None:
    tag = _tag(node)
    if tag in _DROP_TAGS or _is_hidden(node):
        return
    if tag in _HEADING_TAGS:
        text = _inline_children(node, base_url, links=links, images=images).strip()
        if text:
            out.append(f"{'#' * _HEADING_TAGS[tag]} {text}")
        return
    if tag == "p":
        text = _inline_children(node, base_url, links=links, images=images).strip()
        if text:
            out.append(text)
        return
    if tag == "hr":
        out.append("---")
        return
    if tag == "pre":
        raw = "".join(node.itertext()).strip("\n")
        if raw.strip():
            language = ""
            for candidate in (node, node.find(".//code") if len(node) else None):
                if candidate is not None:
                    match = _LANGUAGE.search(str(candidate.get("class") or ""))
                    if match:
                        language = match.group(1)
                        break
            out.append(f"```{language}\n{raw}\n```")
        return
    if tag == "blockquote":
        inner: list[str] = []
        _render_children(node, base_url, links=links, images=images, out=inner)
        if inner:
            quoted = "\n".join(f"> {line}" if line else ">" for line in "\n\n".join(inner).split("\n"))
            out.append(quoted)
        return
    if tag in {"ul", "ol"}:
        lines = _render_list(node, base_url, links=links, images=images)
        if lines:
            out.append("\n".join(lines))
        return
    if tag == "table":
        role = str(node.get("role") or "").strip().lower()
        if role in {"presentation", "none"}:
            _render_children(node, base_url, links=links, images=images, out=out)
            return
        rendered = _render_table(node, base_url, links=links, images=images)
        if rendered:
            out.append(rendered)
        return
    if tag == "dt":
        text = _inline_children(node, base_url, links=links, images=images).strip()
        if text:
            out.append(f"**{text}**")
        return
    if tag == "dd":
        text = _inline_children(node, base_url, links=links, images=images).strip()
        if text:
            out.append(f": {text}")
        return
    if tag == "summary":
        text = _inline_children(node, base_url, links=links, images=images).strip()
        if text:
            out.append(f"**{text}**")
        return
    _render_children(node, base_url, links=links, images=images, out=out)


def _render_children(node: Any, base_url: str, *, links: bool, images: bool, out: list[str]) -> None:
    buffer: list[str] = []

    def flush() -> None:
        text = _WS.sub(" ", "".join(buffer)).strip()
        if text:
            out.append(text)
        buffer.clear()

    if node.text:
        buffer.append(_clean(node.text))
    for child in node:
        tag = _tag(child)
        if tag in _DROP_TAGS or _is_hidden(child):
            pass
        elif tag in _BLOCK_TAGS:
            flush()
            _render_block(child, base_url, links=links, images=images, out=out)
        else:
            buffer.append(_inline(child, base_url, links=links, images=images))
        if child.tail:
            buffer.append(_clean(child.tail))
    flush()


def _main_node(doc: Any) -> Any:
    """Best content block by prose weight and link density, or the body."""
    if _tag(doc) == "body":
        body = doc
    else:
        body = doc.find("body")
        if body is None:
            body = doc
    best = body
    best_score = -1.0
    seen = 0
    # Visible text is the expensive part of scoring: without a cache every
    # candidate block re-walks each nested anchor/paragraph, which turns deep
    # pages into O(n^2) work. Hold the node proxy alongside its text so the
    # id-keyed cache stays valid under lxml's proxy reuse.
    text_cache: dict[int, tuple[Any, str]] = {}

    def visible(node: Any, limit: int = 300_000) -> str:
        key = id(node)
        hit = text_cache.get(key)
        if hit is not None and hit[0] is node:
            text = hit[1]
        else:
            text = _visible_text(node)
            text_cache[key] = (node, text)
        return text[:limit]

    for element in body.iter():
        seen += 1
        if seen > _MAX_MAIN_ELEMENTS:
            break
        tag = _tag(element)
        if tag not in {"article", "main", "section", "div", "td"}:
            continue
        if _is_hidden(element):
            continue
        hints = " ".join(
            [
                str(element.get("class") or ""),
                str(element.get("id") or ""),
                str(element.get("role") or ""),
            ]
        ).lower()
        text = visible(element)
        if len(text) < 120:
            continue
        link_chars = sum(len(visible(a, 2000)) for a in element.iter("a"))
        link_density = min(1.0, link_chars / max(1, len(text)))
        paragraphs = sum(1 for p in element.iter("p") if len(visible(p, 4000)) >= 40)
        sentences = text.count(". ") + text.count("! ") + text.count("? ")
        score = len(text) * (1.0 - min(0.85, link_density))
        score += paragraphs * 90.0 + min(sentences, 80) * 6.0
        if tag in {"article", "main"}:
            score += 400.0
        if _POSITIVE_HINT.search(hints):
            score += 200.0
        if _NEGATIVE_HINT.search(hints):
            score -= 400.0
        if score > best_score:
            best_score = score
            best = element
    return best


def _normalize(lines: list[str]) -> str:
    blocks: list[str] = []
    for block in lines:
        text = block.strip("\n")
        if not text.strip():
            continue
        lines_in = [line.rstrip() for line in text.split("\n")]
        while lines_in and not lines_in[0].strip():
            lines_in.pop(0)
        while lines_in and not lines_in[-1].strip():
            lines_in.pop()
        if lines_in:
            blocks.append("\n".join(lines_in))
    return "\n\n".join(blocks).strip()


def html_to_markdown(
    html_text: str,
    url: str = "",
    *,
    selector: str | None = None,
    main_only: bool = False,
    links: bool = True,
    images: bool = True,
    max_chars: int = MAX_OUTPUT_CHARS,
) -> dict[str, Any]:
    """Render bounded Markdown from ``html_text``.

    ``selector`` restricts rendering to the first CSS match. ``main_only``
    scores visible blocks and prefers an article/main content candidate; when
    no block stands out the body is kept. ``links``/``images`` toggle
    destinations; they do not change network behaviour.
    """
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 100:
        raise MarkdownError("max_chars must be an integer >= 100")
    cap = min(max_chars, 200_000)
    xpath = _compile_selector(selector) if selector else ""
    doc = _document(html_text)
    warnings: list[str] = []
    if doc is None:
        return {
            "markdown": "",
            "chars": 0,
            "total_chars": 0,
            "truncated": False,
            "links": bool(links),
            "images": bool(images),
            "main_only": bool(main_only),
            "selector": selector or "",
            "warnings": ["empty_document"],
        }
    root: Any = doc
    if xpath:
        try:
            found = [item for item in doc.xpath(xpath) if hasattr(item, "tag")]
        except Exception as exc:  # pragma: no cover - lxml raises many parser types
            raise MarkdownError(f"selector evaluation failed: {type(exc).__name__}") from exc
        if not found:
            warnings.append("selector_not_found")
            return {
                "markdown": "",
                "chars": 0,
                "total_chars": 0,
                "truncated": False,
                "links": bool(links),
                "images": bool(images),
                "main_only": bool(main_only),
                "selector": selector or "",
                "warnings": warnings,
            }
        root = found[0]
    if main_only:
        root = _main_node(root)
    lines: list[str] = []
    if _tag(root) in _BLOCK_TAGS or _tag(root) in _DROP_TAGS:
        _render_block(root, url, links=links, images=images, out=lines)
    elif _tag(root) in {"a", "img", "code", "strong", "em", "b", "i", "del", "s", "strike"}:
        rendered = _inline(root, url, links=links, images=images).strip()
        if rendered:
            lines.append(rendered)
    else:
        _render_children(root, url, links=links, images=images, out=lines)
    markdown = _normalize(lines)
    total = len(markdown)
    truncated = total > cap
    if truncated:
        cut = markdown[:cap]
        last_break = cut.rfind("\n\n")
        if last_break > cap // 2:
            cut = cut[:last_break]
        markdown = cut.rstrip()
        warnings.append("truncated")
    return {
        "markdown": markdown,
        "chars": len(markdown),
        "total_chars": total,
        "truncated": truncated,
        "links": bool(links),
        "images": bool(images),
        "main_only": bool(main_only),
        "selector": selector or "",
        "warnings": warnings,
    }


def node_to_markdown(
    node: Any,
    base_url: str = "",
    *,
    links: bool = True,
    images: bool = True,
) -> str:
    """Render an lxml node (fragment or element) as Markdown.

    Used by ``browser/extract.py`` for ``type="markdown"`` fields so the
    declarative extractor and the page-level Markdown view share one renderer.
    """
    if node is None:
        return ""
    lines: list[str] = []
    tag = _tag(node)
    if tag in _BLOCK_TAGS:
        _render_block(node, base_url, links=links, images=images, out=lines)
    elif tag in {"a", "img", "code", "strong", "em", "b", "i", "del", "s", "strike"}:
        rendered = _inline(node, base_url, links=links, images=images).strip()
        if rendered:
            lines.append(rendered)
    else:
        _render_children(node, base_url, links=links, images=images, out=lines)
    return _normalize(lines)
