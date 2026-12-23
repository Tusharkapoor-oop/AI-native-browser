"""HTML/PDF to clean text, preserving headings and tables where useful."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field

from lxml import etree as lxml_etree  # type: ignore[attr-defined]
from lxml import html as lxml_html

from .models import DocumentMetadata, DocumentSection, ExtractedDocument

# lxml raises ParserError (not ValueError) on empty or non-XML input; treat it
# like any other unparseable document so a blank response cannot crash extraction.
_parse_errors: tuple[type[BaseException], ...] = (ValueError, TypeError, lxml_etree.ParserError)

ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)
# Bullet/decoration characters surrounding boilerplate labels ("· Skip to
# content •"). Written as escapes so the source stays ASCII and cannot be
# corrupted by an editor's encoding.
BULLET_CHARS = "\u00b7\u2022-\u2013\u2014|[]() "
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Short lines that are almost always site chrome. Long lines are never removed:
# a sentence that happens to contain "subscribe" is content.
BOILERPLATE = {
    "skip to content",
    "skip to main content",
    "skip navigation",
    "accept all",
    "accept all cookies",
    "reject all",
    "cookie settings",
    "manage cookies",
    "sign in",
    "log in",
    "subscribe",
    "newsletter",
    "advertisement",
    "share this article",
    "share on facebook",
    "share on twitter",
    "share on linkedin",
    "table of contents",
    "back to top",
    "all rights reserved",
    "privacy policy",
    "terms of service",
    "terms of use",
    "follow us",
    "read more",
    "load more",
    "view comments",
    "leave a comment",
}

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$", re.MULTILINE)

# Tags to strip during sanitization.
_NOISE_TAGS = {
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "button",
    "script",
    "style",
    "noscript",
    "iframe",
    "embed",
    "object",
    "svg",
    "canvas",
    "figure",
    "menu",
    "dialog",
}

# Class/id/name patterns that indicate boilerplate.
_NOISE_PATTERNS = tuple(
    re.compile(p, re.I)
    for p in (
        r"\bnav\b",
        r"\bmenu\b",
        r"\bdrawer\b",
        r"\bmodal\b",
        r"\bpopup\b",
        r"\bbanner\b",
        r"\bcookie\b",
        r"\bconsent\b",
        r"\bsubscribe\b",
        r"\bnewsletter\b",
        r"\bsocial\b",
        r"\bshare\b",
        r"\bcomments\b",
        r"\brelated\b",
        r"\bsidebar\b",
        r"\bwidget\b",
        r"\bsponsored\b",
        r"\b(?:ad|ads)[-_]?",
        r"\b(?:head|foot|aside)[-_]?",
        r"\bsign[-_]?in\b",
        r"\blogin\b",
        r"\bpaywall\b",
    )
)

_PAYWALL_KEYWORDS = {
    "paywall",
    "paywalling",
    "subscribe to read",
    "subscribe now",
    "login to read",
    "log in to read",
    "sign in to read",
    "register to read",
    "subscription required",
    "member-only",
    "members-only",
    "premium article",
}


def _is_hidden(el: lxml_html.HtmlElement) -> bool:
    style = (el.get("style") or "").lower()
    display_none = re.search(r"display\s*:\s*none", style) is not None
    visibility = re.search(r"visibility\s*:\s*hidden", style) is not None
    hidden_attr = el.get("aria-hidden") == "true" or el.get("hidden") is not None
    return display_none or visibility or hidden_attr


def _has_boilerplate_marker(el: lxml_html.HtmlElement) -> bool:
    for attr in ("class", "id", "name", "role", "aria-label"):
        val = (el.get(attr) or "").lower()
        if not val:
            continue
        for pat in _NOISE_PATTERNS:
            if pat.search(val):
                return True
    return False


def _is_ad_iframe(el: lxml_html.HtmlElement) -> bool:
    tag = el.tag if isinstance(el.tag, str) else ""
    if tag in {"iframe", "embed"}:
        src = (el.get("src") or "").lower()
        if any(x in src for x in ("googleads", "doubleclick", "adsystem", "amazon-adsystem", "googlesyndication")):
            return True
    return False


def sanitize_html(tree: lxml_html.HtmlElement) -> lxml_html.HtmlElement:
    """Remove navigational/boilerplate nodes and hidden elements from a tree."""
    root = tree

    # Strip comments first.
    for comment in root.xpath("//comment()"):
        if comment.getparent() is not None:
            comment.getparent().remove(comment)

    for el in list(root.iter()):
        tag = el.tag if isinstance(el.tag, str) else ""
        if not tag:
            continue
        remove = tag in _NOISE_TAGS or _has_boilerplate_marker(el) or _is_hidden(el) or _is_ad_iframe(el)
        if remove and el.getparent() is not None:
            try:
                el.getparent().remove(el)
            except ValueError:
                pass

    return root


@dataclass
class ExtractedDoc:
    url: str
    final_url: str
    title: str
    text: str
    fetched_at: str
    sha256: str
    kind: str = "html"
    author: str | None = None
    published: str | None = None
    sitename: str | None = None
    updated: str | None = None
    canonical_url: str | None = None
    language: str | None = None
    reading_time: int | None = None
    truncated: bool = False
    needs_browser: bool = False
    links: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    site_name: str | None = None
    page_type: str = "unknown"

    def date_iso(self) -> str | None:
        return normalize_date(self.published)


def normalize_date(value: str | None) -> str | None:
    if not value:
        return None
    from ..search.base import parse_date

    return parse_date(value)


def _clean_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.translate(ZERO_WIDTH)
    text = CONTROL.sub(" ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            lines.append(line)
            continue
        stripped = line.strip()
        if not in_fence and stripped and len(stripped) <= 60:
            # Strip common bullet/marker characters before matching boilerplate.
            probe = stripped.strip(BULLET_CHARS).lower()
            if probe in BOILERPLATE:
                continue
        # GitHub-style source tables emit one line number per line; they are
        # not content and they bloat both tokens and sentence splitting.
        if not in_fence and stripped.isdigit() and len(stripped) <= 4:
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _is_js_shell(html_text: str) -> bool:
    low = html_text.lower()
    if len(re.sub(r"<[^>]+>", " ", html_text)) > 1200:
        return False
    markers = (
        "enable javascript",
        "javascript is required",
        'id="root"',
        "id='root'",
        'id="app"',
        "__next_data__",
        "noscript",
    )
    return any(m in low for m in markers)


def _fallback_extract(html_text: str) -> tuple[str, str]:
    """Last-resort main-content extraction when trafilatura returns little."""
    try:
        doc = lxml_html.fromstring(html_text)
    except _parse_errors:
        return "", ""
    title = ""
    t = doc.find(".//title")
    if t is not None:
        title = " ".join(t.text_content().split())
    for bad in doc.xpath("//script|//style|//noscript|//nav|//footer|//aside|//form"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)
    roots = doc.xpath("//main|//article|//*[@role='main']")
    root = roots[0] if roots else doc.body
    if root is None:
        return title, ""
    parts: list[str] = []
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag in {"h1", "h2", "h3", "h4"}:
            txt = " ".join(el.text_content().split())
            if txt:
                parts.append("#" * int(tag[1]) + " " + txt)
        elif tag in {"p", "li", "pre", "blockquote", "td", "th"}:
            txt = " ".join(el.text_content().split())
            if len(txt) > 20:
                parts.append(txt)
    return title, _clean_text("\n\n".join(parts))


def _extract_json_ld_author(html_text: str) -> str | None:
    for m in re.finditer(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>([\s\S]*?)</script>", html_text):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        authors: list[str] = []
        author_list = data if isinstance(data, list) else [data]
        for item in author_list:
            if not isinstance(item, dict):
                continue
            for key in ("author", "creator"):
                a = item.get(key)
                if isinstance(a, dict):
                    authors.append(a.get("name", ""))
                elif isinstance(a, list):
                    for entry in a:
                        if isinstance(entry, dict):
                            authors.append(entry.get("name", ""))
                        elif isinstance(entry, str):
                            authors.append(entry)
        author = next((a.strip() for a in authors if a and isinstance(a, str)), None)
        if author:
            return author[:300]
    return None


def _parse_iso_duration(value: str) -> int | None:
    """Convert PTxxMxxS duration string to minutes."""
    if not value:
        return None
    if value.upper().startswith("PT"):
        mins = re.search(r"(\d+)M", value)
        secs = re.search(r"(\d+)S", value)
        total = 0.0
        if mins:
            total += int(mins.group(1)) * 60
        if secs:
            total += int(secs.group(1))
        return max(1, int(total / 60))
    if value.isdigit():
        return int(value)
    return None


def extract_meta(html_text: str, url: str = "") -> DocumentMetadata:
    """Cheap metadata extraction via lxml (trafilatura metadata is seconds slower).

    Backward-compatible: the returned ``DocumentMetadata`` also behaves as a
    dict with the keys ``title``, ``author``, ``published``, and ``sitename``
    so existing callers continue to work.
    """
    out = DocumentMetadata(url=url)
    try:
        doc = lxml_html.fromstring(html_text)
    except _parse_errors:
        return out
    title = doc.find(".//title")
    if title is not None and title.text_content().strip():
        out.title = " ".join(title.text_content().split())[:300]
    props: dict[str, str | tuple[str, ...]] = {
        "og:title": ("title",),
        "twitter:title": ("title",),
        "og:site_name": ("site_name", "sitename"),
        "article:published_time": ("published",),
        "article:modified_time": ("updated",),
        "date": ("published",),
    }
    og: dict[str, str] = {}
    for meta in doc.xpath("//meta"):
        key = (meta.get("property") or meta.get("name") or "").lower()
        val = (meta.get("content") or "").strip()
        if not val:
            continue
        if key in props and not getattr(out, props[key][0], None):
            setattr(out, props[key][0], val[:300])
        if key.startswith("og:") or key.startswith("twitter:"):
            og[key] = val

    if not out.site_name and "og:site_name" in og:
        out.site_name = og["og:site_name"][:300]

    canonical = doc.find('.//link[@rel="canonical"]')
    if canonical is not None:
        href = (canonical.get("href") or "").strip()
        if href:
            out.canonical_url = href[:500]

    html_tag = doc.find(".")
    if html_tag is not None and isinstance(html_tag.tag, str) and html_tag.tag == "html":
        lang = (html_tag.get("lang") or "").strip()
        if lang:
            out.language = lang[:10].lower()

    # Prefer explicit meta tags for author; JSON-LD can be generic.
    if not out.author:
        for meta in doc.xpath("//meta"):
            name = (meta.get("name") or "").lower()
            if name in {"author", "article:author", "twitter:creator"}:
                val = (meta.get("content") or "").strip()
                if val:
                    out.author = val[:300]
                    break

    # JSON-LD fills gaps, but it must not override explicit meta.
    _apply_json_ld(html_text, out)
    if not out.author:
        author = _extract_json_ld_author(html_text)
        if author:
            out.author = author[:300]

    if not out.reading_time:
        for meta in doc.xpath("//meta"):
            name = (meta.get("property") or meta.get("name") or "").lower()
            val = (meta.get("content") or "").strip()
            if name in {
                "twitter:data1",
                "og:reading_time",
                "reading_time",
                "article:reading_time",
            }:
                minutes = _parse_iso_duration(val)
                if minutes:
                    out.reading_time = minutes
                    break
        if out.reading_time is None:
            meta_time = doc.xpath('//meta[@itemprop="timeRequired"]')
            if meta_time:
                minutes = _parse_iso_duration((meta_time[0].get("content") or "").strip())
                if minutes:
                    out.reading_time = minutes

    if not out.published:
        for meta in doc.xpath("//meta[@itemprop='datePublished']"):
            val = (meta.get("content") or "").strip()
            if val:
                out.published = val[:300]
                break
    if not out.published:
        m = re.search(r'"datePublished"\s*:\s*"([^"]{4,40})"', html_text)
        if m:
            out.published = m.group(1)
    if not out.updated:
        for meta in doc.xpath("//meta[@itemprop='dateModified']"):
            val = (meta.get("content") or "").strip()
            if val:
                out.updated = val[:300]
                break
    if not out.updated:
        m = re.search(r'"dateModified"\s*:\s*"([^"]{4,40})"', html_text)
        if m:
            out.updated = m.group(1)
    return out


def _apply_json_ld(html_text: str, out: DocumentMetadata) -> None:
    """Patch metadata from JSON-LD blocks."""
    for m in re.finditer(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>([\s\S]*?)</script>", html_text):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_type = item.get("@type") or ""
            if isinstance(raw_type, str):
                item_type = raw_type.lower()
            elif isinstance(raw_type, (list, tuple)):
                item_type = next((str(t).lower() for t in raw_type if isinstance(t, str)), "")
            else:
                item_type = ""
            # JSON-LD keys are camelCase (``datePublished``); compare lowercased
            # so both spellings are honoured.
            lowered = {str(key).lower(): value for key, value in item.items()}
            if "datepublished" in lowered and not out.published:
                out.published = str(lowered["datepublished"])[:300]
            if "datemodified" in lowered and not out.updated:
                out.updated = str(lowered["datemodified"])[:300]
            if item_type in {"newsarticle", "article", "blogposting"}:
                if "author" in lowered and not out.author:
                    author = lowered["author"]
                    if isinstance(author, list):
                        author = author[0] if author else ""
                    if isinstance(author, dict):
                        author = author.get("name", "")
                    if isinstance(author, str):
                        out.author = author[:300]


def _classify_page(html_text: str, meta: DocumentMetadata, sections: list[DocumentSection]) -> str:
    low = html_text.lower()
    article_signals = sum(
        1
        for s in (
            'typeof="article"',
            'property="article',
            "article:published_time",
            "datepublished",
            "published",
            "<article",
        )
        if s in low
    )
    doc_signals = sum(
        1
        for s in (
            "<nav aria-label",
            'class="documentation',
            'class="docs',
            "docsearch",
            "<details",
            "<summary",
        )
        if s in low
    )
    if meta.published or article_signals >= 2 or 'itemtype="https://schema.org/article"' in low:
        return "article"
    if doc_signals >= 2 or any(
        s.level and s.heading and "documentation" in (s.heading or "").lower() for s in sections[:5]
    ):
        return "documentation"
    index_signals = sum(
        1
        for s in (
            'class="archive"',
            'class="listing"',
            "pagination",
            'class="index"',
        )
        if s in low
    )
    if index_signals >= 1:
        return "index"
    return "unknown"


def _extract_sections(markdown: str) -> list[DocumentSection]:
    """Build document sections from markdown headings."""
    sections: list[DocumentSection] = []
    matches = list(HEADING_RE.finditer(markdown))
    for i, m in enumerate(matches):
        level = len(m.group(1))
        heading = m.group(2).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        content = markdown[start:end].strip()
        sections.append(DocumentSection(level=level, heading=heading, content=content, start=start, end=end))
    return sections


def _detect_paywall(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in _PAYWALL_KEYWORDS)


def _extract_links(html_text: str, url: str) -> list[tuple[str, str]]:
    links: list[tuple[str, str]] = []
    try:
        doc = lxml_html.fromstring(html_text)
    except _parse_errors:
        return links
    base = url
    for a in doc.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        from ..urls import normalize_url

        canon = normalize_url(href, base=base)
        if not canon:
            continue
        text_a = " ".join(a.text_content().split())[:160]
        links.append((canon, text_a))
        if len(links) >= 400:
            break
    return links


def extract_html(html_text: str, url: str, *, include_links: bool = False) -> ExtractedDoc:
    import trafilatura

    from ..errors import ErrCode, WebLensError

    meta = extract_meta(html_text, url)

    title = meta.title.strip() if meta.title else ""
    author = meta.author.strip() if meta.author else None
    published = meta.published.strip() if meta.published else None

    tree = None
    try:
        tree = lxml_html.fromstring(html_text)
        tree = sanitize_html(tree)
        input_html = lxml_html.tostring(tree, encoding="unicode")
    except _parse_errors:
        input_html = html_text

    text = ""
    try:
        text = (
            trafilatura.extract(
                input_html,
                url=url,
                output_format="markdown",
                include_formatting=True,
                include_tables=True,
                include_links=include_links,
                include_comments=False,
                deduplicate=False,
                fast=True,
                favor_precision=False,
                favor_recall=False,
            )
            or ""
        )
    except Exception:
        text = ""
    if len(text) < 200:
        fb_title, fb_text = _fallback_extract(html_text)
        if len(fb_text) > len(text):
            text = fb_text
            title = title or fb_title
    text = _clean_text(text)
    if not title:
        try:
            doc = lxml_html.fromstring(html_text)
            t = doc.find(".//title")
            if t is not None:
                title = " ".join(t.text_content().split())
        except _parse_errors:
            pass

    warnings: list[str] = []
    needs_browser = len(text) < 200 and _is_js_shell(html_text)
    if needs_browser:
        warnings.append("javascript_required")
    if len(text) < 200:
        warnings.append("low_content")
    if _detect_paywall(html_text):
        raise WebLensError("paywall/subscription required", code=ErrCode.PAYWALL)

    links: list[tuple[str, str]] = _extract_links(html_text, url) if include_links else []

    sections = _extract_sections(text)
    page_type = _classify_page(html_text, meta, sections)

    return ExtractedDoc(
        url=url,
        final_url=url,
        title=meta.title or url,
        text=text,
        fetched_at="",
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        kind="html",
        author=author,
        published=published,
        sitename=meta.site_name,
        updated=meta.updated,
        canonical_url=meta.canonical_url,
        language=meta.language,
        reading_time=meta.reading_time,
        needs_browser=needs_browser,
        links=links,
        warnings=warnings,
        site_name=meta.site_name,
        page_type=page_type,
    )


def extract_plain(text: str, url: str, title: str = "") -> ExtractedDoc:
    cleaned = _clean_text(text)
    return ExtractedDoc(
        url=url,
        final_url=url,
        title=title or url,
        text=cleaned,
        fetched_at="",
        sha256=hashlib.sha256(cleaned.encode()).hexdigest(),
        kind="text",
        warnings=["low_content"] if len(cleaned) < 200 else [],
    )


def extract_pdf(body: bytes, url: str) -> ExtractedDoc:
    # pymupdf is an optional dependency (`pip install weblens[pdf]`) because it is
    # a 25 MB wheel that only matters for PDF extraction, not for search or HTML.
    # The import therefore lives INSIDE the try: without the extra installed, a
    # PDF fetch must degrade to a reported `pdf_support_missing` failure rather
    # than raise ModuleNotFoundError out of the extraction path.
    try:
        import pymupdf
    except ImportError:
        return ExtractedDoc(
            url=url,
            final_url=url,
            title=url,
            text="",
            fetched_at="",
            sha256="",
            kind="pdf",
            warnings=["pdf_support_missing"],
        )

    warnings: list[str] = []
    try:
        doc = pymupdf.open(stream=body, filetype="pdf")
    except Exception:
        return ExtractedDoc(
            url=url,
            final_url=url,
            title=url,
            text="",
            fetched_at="",
            sha256="",
            kind="pdf",
            warnings=["pdf_parse_failed"],
        )
    try:
        if doc.needs_pass:
            return ExtractedDoc(
                url=url,
                final_url=url,
                title=url,
                text="",
                fetched_at="",
                sha256="",
                kind="pdf",
                warnings=["pdf_encrypted"],
            )
        page_count = doc.page_count
        pages: list[str] = []
        for i in range(min(page_count, 40)):
            try:
                page_text = doc[i].get_text() or ""
            except Exception:  # noqa: S112 - skip unreadable PDF pages
                continue
            t = _clean_text(page_text if isinstance(page_text, str) else str(page_text))
            if t:
                pages.append(f"## Page {i + 1}\n\n{t}")
        text = "\n\n".join(pages)
        if page_count > 40:
            warnings.append("pdf_truncated_40_pages")
        if not text:
            warnings.append("pdf_no_text_layer")
        meta = doc.metadata or {}
        title = meta.get("title") or ""
        author = meta.get("author") or ""
        return ExtractedDoc(
            url=url,
            final_url=url,
            title=(title.strip() or url) if isinstance(title, str) else url,
            text=text,
            fetched_at="",
            sha256=hashlib.sha256(text.encode()).hexdigest(),
            kind="pdf",
            author=author.strip() or None if isinstance(author, str) else None,
            warnings=warnings,
        )
    finally:
        doc.close()


def age_days(iso: str | None) -> int | None:
    from datetime import date

    from ..search.base import parse_date

    parsed = parse_date(iso)
    if not parsed:
        return None
    try:
        d = date.fromisoformat(parsed)
    except ValueError:
        return None
    return (date.today() - d).days


def heading_of(text: str, offset: int) -> str | None:
    """Nearest preceding markdown heading for a character offset."""
    head = text[:offset]
    matches = list(HEADING_RE.finditer(head))
    if not matches:
        return None
    return matches[-1].group(2)[:120]


def to_extracted_document(doc: ExtractedDoc) -> ExtractedDocument:
    """Convert legacy dataclass into the new Pydantic model."""
    metadata = DocumentMetadata(
        url=doc.url,
        final_url=doc.final_url,
        title=doc.title,
        author=doc.author,
        published=doc.published,
        updated=getattr(doc, "updated", None),
        canonical_url=getattr(doc, "canonical_url", None),
        site_name=getattr(doc, "site_name", None) or getattr(doc, "sitename", None),
        language=getattr(doc, "language", None),
        reading_time=getattr(doc, "reading_time", None),
        fetched_at=doc.fetched_at,
        sha256=doc.sha256,
        kind=doc.kind,
        page_type=getattr(doc, "page_type", "unknown"),
    )
    return ExtractedDocument(
        metadata=metadata,
        markdown=doc.text,
        sections=_extract_sections(doc.text),
        links=doc.links,
        warnings=doc.warnings,
        needs_browser=doc.needs_browser,
        truncated=doc.truncated,
    )
