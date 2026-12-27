"""Deterministic semantic snapshot of a rendered page.

A raw DOM is useless to a model: thousands of nodes, most invisible, none
addressable. Browser MCP emits a full accessibility tree, which is accurate but
enormous. This module produces the middle view that agents actually need:

* only elements a user could perceive or act on,
* a stable ``ref`` (e1, e2, ...) per element so the model can act on it,
* a CSS selector that survives serialisation as a fallback,
* main text extracted with the same reader the extraction path already trusts,
* every string truncated to a caller-supplied token budget.

The output is a pure function of the HTML. No network, no clock, no randomness,
so it can be unit-tested and replayed.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

from lxml import html as lxml_html

from ..browser.redaction import is_secret_autocomplete, is_secret_element
from ..tokens import count_tokens, truncate_tokens
from ..urls import is_http_url, strip_tracking
from .models import ElementRef, PageSnapshot

# Tags that carry no user-visible content or interaction.
_DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "canvas",
        "meta",
        "link",
        "head",
        "base",
        "source",
        "track",
        "xml",
    }
)

_ROLE_BY_TAG = {
    "a": "link",
    "button": "button",
    "select": "combobox",
    "textarea": "textbox",
    "option": "option",
    "h1": "heading",
    "h2": "heading",
    "h3": "heading",
    "h4": "heading",
    "h5": "heading",
    "h6": "heading",
    "img": "image",
    "form": "form",
    "table": "table",
    "dialog": "dialog",
    "iframe": "iframe",
}

# Tags whose implicit role can be interactive or structural. Any other tag is
# only inspected when it carries an explicit ``role`` attribute; skipping the
# rest of a large DOM here removes most of the element-scan work.
_CANDIDATE_TAGS = frozenset(
    {"a", "button", "select", "textarea", "option", "form", "table", "dialog", "iframe", "input"}
)

_ROLE_BY_INPUT_TYPE = {
    "text": "textbox",
    "email": "textbox",
    "tel": "textbox",
    "url": "textbox",
    "password": "textbox",
    "number": "textbox",
    "date": "textbox",
    "datetime-local": "textbox",
    "time": "textbox",
    "month": "textbox",
    "week": "textbox",
    "search": "searchbox",
    "checkbox": "checkbox",
    "radio": "radio",
    "submit": "button",
    "button": "button",
    "reset": "button",
    "file": "button",
    "range": "other",
    "color": "other",
    "hidden": "other",
}

_INTERACTIVE_ROLES = frozenset(
    {
        "link",
        "button",
        "textbox",
        "searchbox",
        "checkbox",
        "radio",
        "combobox",
        "listbox",
        "option",
        "tab",
        "menuitem",
    }
)

_ARIA_ROLES = frozenset(
    {
        "link",
        "button",
        "textbox",
        "searchbox",
        "checkbox",
        "radio",
        "combobox",
        "listbox",
        "option",
        "tab",
        "menuitem",
        "heading",
        "dialog",
        "table",
    }
)

_WS = re.compile(r"[ \t\r\f\v]+")
_NEWLINES = re.compile(r"\n{3,}")

_REDACTED = "REDACTED"


def _is_secret_field(el: lxml_html.HtmlElement, input_type: str | None) -> bool:
    """True when a control holds a value the agent must not read back.

    The browser is a content-ingestion path like ``extract_url`` and
    ``crawl_site``, and every one of those scans what it returns. The value of
    a password box must never reach an observation, because an observation
    reaches the model, the evidence list and the logs.

    The decision is delegated to the shared browser redaction policy so the
    snapshot builder and the runtime cannot disagree about which fields are
    secret.
    """
    if input_type == "password":
        return True
    return is_secret_element(
        {
            "input_type": input_type,
            "name": el.get("name") or "",
            "id": el.get("id") or "",
            "placeholder": el.get("placeholder") or "",
        }
    ) or is_secret_autocomplete(el.get("autocomplete") or "")


def _collapse(text: str) -> str:
    return _WS.sub(" ", text or "").strip()


def document_title(html_text: str) -> str:
    """Read the ``<title>`` the way ``build_snapshot`` does, without the rest.

    Used by the native loader and by the lightweight document probe, which
    need the title but not the reader text or element scan. It reuses the
    read-only document parse cache so a following markdown/pagemeta view of
    the same HTML does not parse the document a second time.
    """
    if not (html_text or "").strip():
        return ""
    try:
        from ..browser.pagemeta import parse_document

        root = parse_document(html_text)
    except Exception:
        root = None
    if root is None:
        return ""
    return _collapse(root.findtext(".//title") or "")


_SELECTOR_ID = re.compile(r"[A-Za-z0-9_\-]+")


def _sibling_position_uncached(parent: Any, node: Any, tag: str) -> tuple[int, bool]:
    """(1-based same-tag index, whether >1 same-tag sibling) without a cache.

    Walks adjacent siblings with ``getprevious``/``getnext`` so a large parent
    is not re-materialised as a full child list for every candidate. Trees that
    do not support those calls (test doubles) fall back to the child scan.
    """
    getprevious = getattr(node, "getprevious", None)
    getnext = getattr(node, "getnext", None)
    if callable(getprevious) and callable(getnext):
        before = 0
        sibling: Any = getprevious()
        while sibling is not None:
            if isinstance(sibling.tag, str) and sibling.tag == tag:
                before += 1
            sibling = sibling.getprevious()
        has_after = False
        sibling = getnext()
        while sibling is not None:
            if isinstance(sibling.tag, str) and sibling.tag == tag:
                has_after = True
                break
            sibling = sibling.getnext()
        return before + 1, bool(before or has_after)
    siblings = [c for c in parent if isinstance(c.tag, str) and c.tag == tag]
    if len(siblings) > 1:
        try:
            return siblings.index(node) + 1, True
        except ValueError:
            return 1, True
    return 1, False


def _sibling_position(parent: Any, node: Any, tag: str, cache: dict[Any, Any]) -> tuple[int, bool]:
    """Cached same-tag sibling position for one snapshot build.

    Selector generation runs once per actionable element; on list-heavy pages
    the repeated sibling scans over the same parent dominated the build. One
    pass per parent records every child's position for all tags.
    """
    info = cache.get(parent)
    if info is None:
        counts: dict[str, int] = {}
        positions: dict[tuple[Any, str], int] = {}
        for child in parent:
            child_tag = child.tag if isinstance(child.tag, str) else ""
            if not child_tag:
                continue
            count = counts.get(child_tag, 0) + 1
            counts[child_tag] = count
            positions[(child, child_tag)] = count
        info = (counts, positions)
        cache[parent] = info
    counts, positions = info
    multiple = counts.get(tag, 1) > 1
    index = positions.get((node, tag))
    if index is None:
        if multiple:
            return _sibling_position_uncached(parent, node, tag)
        return 1, False
    return index, multiple


def _selector_for(el: lxml_html.HtmlElement, sibling_cache: dict[Any, Any] | None = None) -> str:
    """Short, deterministic CSS selector: id, then a tag+index chain."""
    el_id = (el.get("id") or "").strip()
    if el_id and _SELECTOR_ID.fullmatch(el_id):
        return f"#{el_id}"
    parts: list[str] = []
    node: lxml_html.HtmlElement | None = el
    depth = 0
    while node is not None and depth < 4:
        tag = node.tag if isinstance(node.tag, str) else "node"
        if tag in {"html", "body"}:
            break
        parent = node.getparent()
        if parent is None:
            parts.append(tag)
            break
        if sibling_cache is not None:
            index, multiple = _sibling_position(parent, node, tag, sibling_cache)
        else:
            index, multiple = _sibling_position_uncached(parent, node, tag)
        parts.append(f"{tag}:nth-of-type({index})" if multiple else tag)
        node = parent
        depth += 1
    return " > ".join(reversed(parts)) if parts else "body"


def _accessible_name(el: lxml_html.HtmlElement) -> str:
    for attr in ("aria-label", "title", "alt", "placeholder", "name", "value"):
        value = (el.get(attr) or "").strip()
        if value:
            return _collapse(value)
    text = _collapse(" ".join(el.itertext()))
    if text:
        return text
    return ""


def _is_hidden(el: lxml_html.HtmlElement) -> bool:
    node: lxml_html.HtmlElement | None = el
    while node is not None:
        if node.get("hidden") is not None:
            return True
        aria_hidden = node.get("aria-hidden")
        if aria_hidden is not None and aria_hidden.strip().lower() == "true":
            return True
        style = node.get("style")
        if style:
            normalized = style.lower().replace(" ", "")
            if "display:none" in normalized or "visibility:hidden" in normalized:
                return True
        parent = node.getparent()
        node = parent if isinstance(parent, lxml_html.HtmlElement) else None
    return False


def _role_for(el: lxml_html.HtmlElement) -> str:
    explicit = (el.get("role") or "").strip().lower()
    if explicit in _ARIA_ROLES:
        return explicit
    tag = el.tag if isinstance(el.tag, str) else ""
    if tag == "input":
        input_type = (el.get("type") or "text").strip().lower()
        return _ROLE_BY_INPUT_TYPE.get(input_type, "textbox")
    if tag == "a":
        if not (el.get("href") or "").strip():
            return "other"
        return "link"
    return _ROLE_BY_TAG.get(tag, "other")


def _main_text(root: lxml_html.HtmlElement, url: str, max_tokens: int) -> tuple[str, bool]:
    """Extract readable text with the existing extraction reader."""
    from ..extract.html import extract_html

    try:
        rendered = lxml_html.tostring(root, encoding="unicode", method="html")
        if not isinstance(rendered, str):  # pragma: no cover - encoding="unicode"
            rendered = rendered.decode("utf-8", "replace")
        doc = extract_html(rendered, url)
        text = (doc.text or "").strip()
    except Exception:
        body = root.find("body")
        text = _collapse(" ".join((body if body is not None else root).itertext()))
    if not text:
        text = _collapse(" ".join(root.itertext()))
    text = _NEWLINES.sub("\n\n", text)
    truncated = False
    if max_tokens > 0:
        text, truncated = truncate_tokens(text, max_tokens)
    return text, truncated


def _heading_list(root: lxml_html.HtmlElement, limit: int = 12) -> list[str]:
    out: list[str] = []
    for tag in ("h1", "h2", "h3"):
        for el in root.iter(tag):
            if _is_hidden(el):
                continue
            text = _collapse(" ".join(el.itertext()))
            if text and text not in out:
                out.append(text)
            if len(out) >= limit:
                return out
    return out


def _kind_for(snapshot: PageSnapshot) -> str:
    if not snapshot.text and not snapshot.elements:
        return "blank"
    if snapshot.status and snapshot.status >= 400:
        return "error"
    roles = {e.role for e in snapshot.elements}
    if "searchbox" in roles:
        return "search"
    if snapshot.forms and ("textbox" in roles or "searchbox" in roles):
        return "form"
    if len(snapshot.elements) > 60:
        return "app"
    return "document"


def build_snapshot(
    html_text: str,
    url: str,
    *,
    status: int | None = None,
    max_tokens: int = 1200,
    max_elements: int = 120,
    rendered: bool = False,
) -> PageSnapshot:
    """Turn rendered HTML into a bounded, addressable snapshot."""
    snapshot = PageSnapshot(url=url, status=status, rendered=rendered)
    if not (html_text or "").strip():
        snapshot.kind = "blank"
        return snapshot

    try:
        root = lxml_html.fromstring(html_text)
    except (lxml_html.etree.ParserError, ValueError) as exc:  # type: ignore[attr-defined]
        snapshot.warnings.append(f"unparseable_html:{type(exc).__name__}")
        return snapshot

    # Title and <base> live in <head>, which is dropped below; capture first.
    title = _collapse(root.findtext(".//title") or "")
    base_href = ""
    base_el = root.find(".//base")
    if base_el is not None and base_el.get("href"):
        base_href = urljoin(url, base_el.get("href") or "")

    # Remove nodes that never contribute visible content.
    for el in list(root.iter()):
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag in _DROP_TAGS:
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)

    text, truncated = _main_text(root, url, max_tokens)
    snapshot.title = title
    snapshot.text = text
    snapshot.truncated = truncated
    snapshot.headings = _heading_list(root)

    # Elements must fit in the remaining budget. Reserve at least half the
    # budget for actionability: a page whose text exhausts the whole allowance
    # would otherwise be unreadable *and* unclickable.
    element_budget = max(200, max_tokens - count_tokens(snapshot.text), max_tokens // 2)

    forms = 0
    links = 0
    idx = 0
    used_tokens = 0
    sibling_cache: dict[Any, Any] = {}
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        tag = el.tag
        if el.get("role") is None and tag not in _CANDIDATE_TAGS:
            continue
        role = _role_for(el)
        is_interactive = role in _INTERACTIVE_ROLES
        is_structural = role in {"form", "table", "dialog", "iframe"}
        if not is_interactive and not is_structural:
            continue
        if _is_hidden(el):
            continue
        if role == "option":
            # Options are surfaced through their parent select, not as peers.
            continue
        name = _accessible_name(el)
        if not name and not is_structural:
            continue
        idx += 1
        ref = f"e{idx}"
        href: str | None = None
        if tag == "a":
            raw_href = (el.get("href") or "").strip()
            if raw_href and not raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
                joined = urljoin(base_href or url, raw_href)
                if is_http_url(joined):
                    href = strip_tracking(joined)
                    links += 1
        if role == "form":
            forms += 1
        options: list[str] | None = None
        input_type: str | None = None
        if tag == "input":
            input_type = (el.get("type") or "text").strip().lower() or "text"
        elif tag == "button":
            # A <button> defaults to submit inside a form, matching the DOM.
            input_type = (el.get("type") or "submit").strip().lower() or "submit"
        value: str | None = None
        if tag in {"input", "textarea"}:
            if _is_secret_field(el, input_type):
                # The control is a secret box: report that it exists and that
                # it holds something, never what it holds.
                value = _REDACTED if (el.get("value") or "").strip() else None
            else:
                value = (el.get("value") or "").strip() or None
                if tag == "textarea":
                    value = _collapse(" ".join(el.itertext()))[:200] or None
        elif tag == "select":
            selected = el.xpath(".//option[@selected]")
            value = _collapse(" ".join(selected[0].itertext())) if selected else None
        if tag == "select":
            opts = [_collapse(" ".join(o.itertext())) for o in el.xpath(".//option")]
            options = [o for o in opts if o][:40] or None
        checked: bool | None = None
        if input_type in {"checkbox", "radio"}:
            checked = el.get("checked") is not None
        disabled = el.get("disabled") is not None or (el.get("aria-disabled") or "").lower() == "true"
        element = ElementRef(
            ref=ref,
            role=role,  # type: ignore[arg-type]
            name=name[:300],
            value=value,
            href=href,
            placeholder=(el.get("placeholder") or "").strip() or None,
            input_type=input_type,
            required=el.get("required") is not None or (el.get("aria-required") or "").lower() == "true",
            checked=checked,
            disabled=True if disabled else None,
            options=options,
            selector=_selector_for(el, sibling_cache),
        )
        cost = count_tokens(name) + count_tokens(element.selector) + 4
        if used_tokens + cost > element_budget or len(snapshot.elements) >= max_elements:
            snapshot.truncated = True
            break
        used_tokens += cost
        snapshot.elements.append(element)

    snapshot.forms = forms
    snapshot.links = links
    snapshot.kind = _kind_for(snapshot)  # type: ignore[assignment]
    snapshot.tokens = count_tokens(snapshot.text) + used_tokens
    if snapshot.status and snapshot.status >= 500:
        snapshot.warnings.append(f"http_{snapshot.status}")
    return snapshot


def snapshot_for_error(url: str, message: str) -> PageSnapshot:
    return PageSnapshot(url=url, kind="error", warnings=[message])
