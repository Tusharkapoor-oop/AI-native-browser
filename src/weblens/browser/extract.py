"""Declarative, selector-based extraction from a live document.

The governed browser already returns readable text and an element list. This
module adds a small, deterministic schema grammar so a model can ask for
structured records instead of re-reading the whole page on every step:

    {
      "container": "article.product",   # optional; default is the document body
      "multiple": true,                 # one record per container match
      "fields": [
        {"name": "title", "selector": "h1"},
        {"name": "price", "selector": ".price", "type": "number"},
        {"name": "href", "selector": "a.buy", "attr": "href", "absolute": true},
        {"name": "sku", "selector": ".sku", "regex": r"SKU:\\s*([A-Z0-9-]+)", "group": 1}
      ]
    }

Field options:

* ``selector`` - CSS selector relative to the container. Omit it to read the
  container itself.
* ``attr`` - read an attribute instead of text. ``absolute: true`` resolves
  ``href``/``src`` against the page URL.
* ``all`` - return a list of every match rather than the first one.
* ``type`` - ``text`` (default), ``html`` (inner markup), ``outer_html``,
  ``markdown`` (basic structural conversion), or ``number``.
* ``regex`` / ``group`` - keep only the first regex match (default group 0).
* ``replace`` - ``[[from, to], ...]`` or ``{"from": ..., "to": ...}`` or
  ``{old: new}``.
* ``limit`` - cap list length for ``all`` fields.

It is a pure function of HTML plus a schema. It never fetches, executes script,
or follows links. Every string is bounded; malformed schemas fail closed.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin

from cssselect import GenericTranslator, SelectorError
from lxml import html as lxml_html

from .redaction import REDACTED, is_secret_element

MAX_FIELDS = 40
MAX_SELECTOR_CHARS = 300
MAX_REGEX_CHARS = 200
MAX_FIELD_LIMIT = 200
MAX_MATCHES = 200
MAX_TEXT_CHARS = 20_000
_DEFAULT_LIMIT = 50
_ALLOWED_TYPES = frozenset({"text", "html", "outer_html", "markdown", "number"})
_WS = re.compile(r"[ \t\r\f\v]+")
_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


class ExtractionSchemaError(ValueError):
    """Raised when an extraction schema is malformed or unsafe to evaluate."""


def _collapse(value: str) -> str:
    return _WS.sub(" ", value or "").strip()


def _bounded(value: str, limit: int = MAX_TEXT_CHARS) -> str:
    return value if len(value) <= limit else value[:limit]


def _compile_selector(selector: str) -> str:
    raw = str(selector or "").strip()
    if not raw:
        raise ExtractionSchemaError("selector must be a non-empty string")
    if len(raw) > MAX_SELECTOR_CHARS:
        raise ExtractionSchemaError(f"selector exceeds {MAX_SELECTOR_CHARS} characters")
    try:
        return str(GenericTranslator().css_to_xpath(raw))
    except SelectorError as exc:
        raise ExtractionSchemaError(f"invalid CSS selector: {raw!r}") from exc


def _select(node: Any, xpath: str) -> list[Any]:
    try:
        found = node.xpath(xpath)
    except Exception as exc:  # pragma: no cover - lxml raises many parser types
        raise ExtractionSchemaError(f"selector evaluation failed: {type(exc).__name__}") from exc
    return [item for item in found if hasattr(item, "tag")]


def _serialize_html(node: Any) -> str:
    rendered = lxml_html.tostring(node, encoding="unicode", method="html")
    if isinstance(rendered, bytes):
        return rendered.decode("utf-8", errors="replace")
    return str(rendered)


def _inner_html(node: Any) -> str:
    parts: list[str] = []
    if node.text:
        parts.append(node.text)
    for child in node:
        parts.append(_serialize_html(child))
    return "".join(parts)


def _outer_html(node: Any) -> str:
    return _serialize_html(node)


def _to_markdown(node: Any) -> str:
    """Small, predictable HTML-to-Markdown for extracted fragments."""
    out: list[str] = []
    tag = node.tag if isinstance(node.tag, str) else ""
    text = _collapse(" ".join(node.itertext()))
    if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        return f"{'#' * int(tag[1])} {text}" if text else ""
    if tag == "a":
        href = (node.get("href") or "").strip()
        return f"[{text}]({href})" if href else text
    if tag == "img":
        alt = (node.get("alt") or "").strip()
        src = (node.get("src") or "").strip()
        return f"![{alt}]({src})" if src else alt
    if tag == "li":
        return f"- {text}" if text else ""
    if tag in {"p", "div", "section", "article", "blockquote"}:
        for child in node:
            rendered = _to_markdown(child)
            if rendered:
                out.append(rendered)
        if out:
            return "\n\n".join(out)
        return text
    for child in node:
        rendered = _to_markdown(child)
        if rendered:
            out.append(rendered)
    return "\n\n".join(out) if out else text


def _text_of(node: Any) -> str:
    return _bounded(_collapse(" ".join(node.itertext())))


def _secret_node(node: Any) -> bool:
    """True when the element is a credential field, using the same rules as
    observation redaction so extraction cannot become a redaction bypass."""
    tag = node.tag if isinstance(node.tag, str) else ""
    if tag not in {"input", "textarea"}:
        return False
    return is_secret_element(
        {
            "input_type": node.get("type") or "",
            "autocomplete": node.get("autocomplete") or "",
            "name": node.get("name") or "",
            "id": node.get("id") or "",
            "selector": node.get("id") or node.get("name") or "",
            "placeholder": node.get("placeholder") or "",
        }
    )


def _raw_value(node: Any, spec: dict[str, Any], base_url: str) -> Any:
    attr = spec.get("attr")
    kind = str(spec.get("type") or "text").strip().lower()
    if kind not in _ALLOWED_TYPES:
        raise ExtractionSchemaError(f"unsupported field type {kind!r}")
    if _secret_node(node):
        return REDACTED
    if attr:
        value = node.get(str(attr))
        if value is None:
            return None
        value = str(value)
        if spec.get("absolute") and attr.strip().lower() in {"href", "src", "action"}:
            value = urljoin(base_url, value)
        return _bounded(value)
    if kind == "text":
        return _text_of(node)
    if kind == "html":
        return _bounded(_inner_html(node))
    if kind == "outer_html":
        return _bounded(_outer_html(node))
    if kind == "markdown":
        return _bounded(_to_markdown(node))
    # number
    parsed = _NUMBER.search(_text_of(node))
    if parsed is None:
        return None
    token = parsed.group(0).replace(",", "")
    try:
        number = float(token)
    except ValueError:  # pragma: no cover - regex guarantees a numeric token
        return None
    return int(number) if number.is_integer() else number


def _apply_transform(value: Any, spec: dict[str, Any]) -> Any:
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    pattern = spec.get("regex")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern:
            raise ExtractionSchemaError("regex must be a non-empty string")
        if len(pattern) > MAX_REGEX_CHARS:
            raise ExtractionSchemaError(f"regex exceeds {MAX_REGEX_CHARS} characters")
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ExtractionSchemaError(f"invalid regex: {exc}") from exc
        match = compiled.search(value)
        if match is None:
            return None
        group = spec.get("group", 0)
        try:
            value = match.group(group)
        except (IndexError, KeyError, TypeError) as exc:
            raise ExtractionSchemaError(f"invalid regex group {group!r}") from exc
        if value is None:
            return None
    replacements = spec.get("replace")
    if replacements is not None:
        pairs: list[tuple[str, str]] = []
        if isinstance(replacements, dict):
            if "from" in replacements:
                pairs.append((str(replacements.get("from", "")), str(replacements.get("to", ""))))
            else:
                pairs = [(str(key), str(val)) for key, val in replacements.items()]
        elif isinstance(replacements, list):
            for item in replacements:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise ExtractionSchemaError("replace list items must be [from, to] pairs")
                pairs.append((str(item[0]), str(item[1])))
        else:
            raise ExtractionSchemaError("replace must be a mapping or a list of pairs")
        for old, new in pairs:
            if old:
                value = value.replace(old, new)
    return _bounded(value)


def _validate_replace(value: Any) -> None:
    if value is None:
        return
    if isinstance(value, dict):
        return
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ExtractionSchemaError("replace list items must be [from, to] pairs")
        return
    raise ExtractionSchemaError("replace must be a mapping or a list of pairs")


def _parse_field(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ExtractionSchemaError(f"fields[{index}] must be an object")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ExtractionSchemaError(f"fields[{index}].name must be a non-empty string")
    if len(name) > 120:
        raise ExtractionSchemaError(f"fields[{index}].name exceeds 120 characters")
    selector = raw.get("selector")
    if selector is not None:
        if not isinstance(selector, str):
            raise ExtractionSchemaError(f"fields[{index}].selector must be a string")
        _compile_selector(selector)
    attr = raw.get("attr")
    if attr is not None and not isinstance(attr, str):
        raise ExtractionSchemaError(f"fields[{index}].attr must be a string")
    limit = raw.get("limit", _DEFAULT_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= MAX_FIELD_LIMIT):
        raise ExtractionSchemaError(f"fields[{index}].limit must be an integer in 1..{MAX_FIELD_LIMIT}")
    kind = str(raw.get("type") or "text").strip().lower()
    if kind not in _ALLOWED_TYPES:
        raise ExtractionSchemaError(f"unsupported field type {kind!r}")
    pattern = raw.get("regex")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern:
            raise ExtractionSchemaError("regex must be a non-empty string")
        if len(pattern) > MAX_REGEX_CHARS:
            raise ExtractionSchemaError(f"regex exceeds {MAX_REGEX_CHARS} characters")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ExtractionSchemaError(f"invalid regex: {exc}") from exc
    group = raw.get("group", 0)
    if not isinstance(group, int) or isinstance(group, bool):
        raise ExtractionSchemaError("group must be an integer")
    _validate_replace(raw.get("replace"))
    return {
        "name": name,
        "selector": selector,
        "attr": attr,
        "all": bool(raw.get("all", False)),
        "type": kind,
        "absolute": bool(raw.get("absolute", False)),
        "regex": pattern,
        "group": group,
        "replace": raw.get("replace"),
        "limit": limit,
    }


def parse_schema(schema: Any) -> dict[str, Any]:
    """Validate and normalise an extraction schema. Fails closed."""
    if not isinstance(schema, dict):
        raise ExtractionSchemaError("schema must be an object with a fields list")
    fields_raw = schema.get("fields")
    if not isinstance(fields_raw, list) or not fields_raw:
        raise ExtractionSchemaError("schema.fields must be a non-empty list")
    if len(fields_raw) > MAX_FIELDS:
        raise ExtractionSchemaError(f"schema.fields exceeds {MAX_FIELDS} fields")
    fields = [_parse_field(item, index) for index, item in enumerate(fields_raw)]
    names = [field["name"] for field in fields]
    if len(set(names)) != len(names):
        raise ExtractionSchemaError("field names must be unique")
    container = schema.get("container", schema.get("selector"))
    if container is not None:
        if not isinstance(container, str):
            raise ExtractionSchemaError("container must be a CSS selector string")
        _compile_selector(container)
    limit = schema.get("limit", _DEFAULT_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= MAX_MATCHES):
        raise ExtractionSchemaError(f"limit must be an integer in 1..{MAX_MATCHES}")
    multiple = schema.get("multiple")
    if multiple is not None and not isinstance(multiple, bool):
        raise ExtractionSchemaError("multiple must be a boolean")
    return {
        "fields": fields,
        "container": container,
        "multiple": multiple,
        "limit": limit,
    }


def _extract_record(container: Any, fields: list[dict[str, Any]], base_url: str) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for field in fields:
        selector = field["selector"]
        xpath = _compile_selector(selector) if selector else None
        nodes = _select(container, xpath) if xpath is not None else [container]
        limit = field["limit"] if field["all"] else 1
        values: list[Any] = []
        for node in nodes[:limit if field["all"] else 1]:
            values.append(_apply_transform(_raw_value(node, field, base_url), field))
        if field["all"]:
            record[field["name"]] = values
        else:
            record[field["name"]] = values[0] if values else None
    return record


def extract_from_html(html_text: str, schema: Any, *, base_url: str = "") -> dict[str, Any]:
    """Run ``schema`` against ``html_text`` and return JSON-ready records."""
    parsed = parse_schema(schema)
    source = html_text or ""
    try:
        root = lxml_html.fromstring(source) if source.strip() else lxml_html.document_fromstring("<html></html>")
    except (lxml_html.etree.ParserError, ValueError) as exc:  # type: ignore[attr-defined]
        return {"status": "error", "err": "extract_failed", "msg": f"unparseable HTML: {type(exc).__name__}"}

    container_selector = parsed["container"]
    if container_selector:
        containers = _select(root, _compile_selector(container_selector))
        if not containers:
            return {"status": "ok", "records": [], "count": 0, "warnings": ["container_not_found"]}
    else:
        body = root.find("body")
        containers = [body if body is not None else root]

    multiple = parsed["multiple"]
    if multiple is None:
        multiple = len(containers) > 1
    if multiple:
        selected = containers[: parsed["limit"]]
        records = [_extract_record(node, parsed["fields"], base_url) for node in selected]
    else:
        records = [_extract_record(containers[0], parsed["fields"], base_url)]
    warnings: list[str] = []
    if multiple and len(containers) > len(records):
        warnings.append(f"truncated_to_{len(records)}_records")
    return {
        "status": "ok",
        "records": records,
        "count": len(records),
        "warnings": warnings,
    }


def schema_summary(schema: Any) -> str:
    """Compact JSON form used in activity logs (never echoes page content)."""
    parsed = parse_schema(schema)
    return json.dumps(
        {
            "container": parsed["container"],
            "multiple": parsed["multiple"],
            "fields": [field["name"] for field in parsed["fields"]],
        },
        separators=(",", ":"),
    )
