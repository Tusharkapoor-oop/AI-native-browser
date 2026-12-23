"""LLM-ready rendering of search payloads.

The JSON payload is the canonical wire format and the one the tests pin. This
module adds a token-efficient view for callers that put search results straight
into a model context, where JSON quoting, repeated keys and escaping cost tokens
without adding information.

Two renderings are supported and both are pure functions:

``markdown``
    A compact numbered list with real links, one line of date, one short
    snippet. No HTML, no navigation, no boilerplate.

``text``
    The same content without link syntax, for models or terminals that mangle
    markdown links.

Design rules:

* Rendering never invents fields. A missing date or snippet is simply omitted.
* Titles and snippets are clipped on a word boundary, never mid-token.
* Link text is escaped, so a title containing ``[``, ``]`` or ``*`` cannot break
  the document the model reads.
* The output is deterministic: the same payload always renders identically.
"""

from __future__ import annotations

import re
from typing import Any, Final

MAX_TITLE_CHARS: Final = 180
MAX_SNIPPET_CHARS: Final = 320

_MD_SPECIAL: Final = re.compile(r"([\\`*_[\]()#+!|<>])")
_WS: Final = re.compile(r"\s+")


def _text(value: Any) -> str:
    return _WS.sub(" ", str(value)).strip() if value is not None else ""


def _clip(value: str, limit: int) -> tuple[str, bool]:
    """Clip on a word boundary. Returns the text and whether it was cut."""
    if len(value) <= limit:
        return value, False
    head = value[:limit]
    cut = head.rfind(" ")
    if cut >= limit // 2:
        head = head[:cut]
    return head.rstrip(" ,.;:-") + "…", True


def _escape_link_text(value: str) -> str:
    return _MD_SPECIAL.sub(r"\\\1", value)


def _escape_url(value: str) -> str:
    # Parentheses and whitespace terminate a markdown destination unless the
    # destination is angle-bracketed; percent-encoding is the safe, lossless fix.
    return value.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _field(item: dict[str, Any], short: str, long: str) -> str:
    value = item.get(short)
    if value in (None, ""):
        value = item.get(long)
    return _text(value)


def _results(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("res")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _header(payload: dict[str, Any]) -> list[str]:
    query = _text(payload.get("q"))
    lines = [f"# {query}" if query else "# Search results"]
    meta: list[str] = []
    rows = _results(payload)
    if rows:
        meta.append(f"{len(rows)} result{'s' if len(rows) != 1 else ''}")
    if payload.get("ms"):
        meta.append(f"{int(payload['ms'])} ms")
    if meta:
        lines.append("  ".join(meta))
    warnings = payload.get("warn")
    if isinstance(warnings, list) and warnings:
        lines.append("warnings: " + ", ".join(_text(w) for w in warnings))
    failures = payload.get("fail")
    if isinstance(failures, dict) and failures:
        lines.append(
            "failed: "
            + ", ".join(f"{_text(k)}={_text(v)}" for k, v in sorted(failures.items()))
        )
    options = payload.get("opts")
    if isinstance(options, dict) and options:
        effective = {k: v for k, v in options.items() if v not in (None, "general")}
        if effective:
            lines.append(
                "filters: " + ", ".join(f"{_text(k)}={_text(v)}" for k, v in effective.items())
            )
    return lines


def render_markdown(
    payload: dict[str, Any],
    *,
    max_snippet_chars: int = MAX_SNIPPET_CHARS,
    max_title_chars: int = MAX_TITLE_CHARS,
) -> str:
    """Render a search payload as compact, LLM-ready markdown."""
    lines = _header(payload)
    rows = _results(payload)
    if not rows:
        status = _text(payload.get("status"))
        if status and status != "ok":
            lines.append("")
            lines.append(f"No results (status: {status}).")
        else:
            lines.append("")
            lines.append("No results.")
        return "\n".join(lines).rstrip() + "\n"

    lines.append("")
    for index, item in enumerate(rows, start=1):
        title = _clip(_field(item, "t", "title"), max_title_chars)[0]
        url = _field(item, "u", "url")
        snippet = _clip(_field(item, "s", "snippet"), max_snippet_chars)[0]
        date = _field(item, "d", "date")

        if title and url:
            lines.append(f"{index}. [{_escape_link_text(title)}]({_escape_url(url)})")
        elif url:
            lines.append(f"{index}. <{_escape_url(url)}>")
        elif title:
            lines.append(f"{index}. {_escape_link_text(title)}")
        else:  # pragma: no cover - a result without a title or URL is dropped upstream
            continue

        meta = []
        if date:
            meta.append(date)
        if meta:
            lines.append("   " + " · ".join(meta))
        if snippet:
            lines.append(f"   {snippet}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_text(
    payload: dict[str, Any],
    *,
    max_snippet_chars: int = MAX_SNIPPET_CHARS,
    max_title_chars: int = MAX_TITLE_CHARS,
) -> str:
    """Render a search payload as plain text with no link syntax."""
    lines = _header(payload)
    rows = _results(payload)
    if not rows:
        lines.append("")
        lines.append("No results.")
        return "\n".join(lines).rstrip() + "\n"

    lines.append("")
    for index, item in enumerate(rows, start=1):
        title = _clip(_field(item, "t", "title"), max_title_chars)[0]
        url = _field(item, "u", "url")
        snippet = _clip(_field(item, "s", "snippet"), max_snippet_chars)[0]
        date = _field(item, "d", "date")

        heading = title or url
        if not heading:  # pragma: no cover - see render_markdown
            continue
        lines.append(f"{index}. {heading}")
        if url:
            lines.append(f"   {url}")
        if date:
            lines.append(f"   {date}")
        if snippet:
            lines.append(f"   {snippet}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render(payload: dict[str, Any], fmt: str) -> str:
    """Dispatch on a validated format name."""
    if fmt == "markdown":
        return render_markdown(payload)
    if fmt == "text":
        return render_text(payload)
    raise ValueError(f"unsupported render format: {fmt!r}")
