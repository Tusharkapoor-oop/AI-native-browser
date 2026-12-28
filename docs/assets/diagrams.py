"""Generate the hand-built SVG diagrams used by the README.

No external libraries and no runtime JavaScript: three static SVG files are
written with plain geometry so they stay crisp on GitHub, in offline docs and in
print. Run from the repository root::

    python docs/assets/diagrams.py            # writes docs/assets/*.svg
    python docs/assets/diagrams.py --out DIR  # custom output folder

Diagrams:

* ``architecture.svg``   - the whole request path: entry, governed runtime,
                           wire policy, engines, views/actions, evidence;
* ``read-pipeline.svg``  - URL to bounded view: egress, landing, challenge,
                           capture, one cached parse, output;
* ``action-lifecycle.svg`` - prepare -> approve -> execute -> verify and the
                           three ``semantic_status`` verdicts.
"""

# ruff: noqa: E501 - SVG text rows are authored as readable literal lines.

from __future__ import annotations

import argparse
from pathlib import Path
from xml.sax.saxutils import escape

BG = "#0d1117"
PANEL = "#161b22"
PANEL2 = "#1a2230"
BORDER = "#30363d"
TEXT = "#e6edf3"
MUTED = "#9aa7b4"
DIM = "#7d8590"
BLUE = "#58a6ff"
GREEN = "#3fb950"
AMBER = "#d29922"
RED = "#f85149"
PURPLE = "#bc8cff"
TEAL = "#39c5cf"
PINK = "#f778ba"
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Consolas,'Liberation Mono',Menlo,monospace"

MARKER_COLORS = {
    "muted": MUTED,
    "blue": BLUE,
    "green": GREEN,
    "amber": AMBER,
    "red": RED,
    "purple": PURPLE,
    "teal": TEAL,
}


# --- primitives -----------------------------------------------------------------


def esc(value: object) -> str:
    return escape(str(value))


def t(
    x: float,
    y: float,
    value: object,
    *,
    size: float = 12,
    fill: str = TEXT,
    weight: int = 400,
    mono: bool = False,
    anchor: str = "start",
    opacity: float = 1.0,
    spacing: float | None = None,
) -> str:
    attrs = [f'x="{x:g}"', f'y="{y:g}"', f'font-size="{size:g}"', f'fill="{fill}"']
    if weight != 400:
        attrs.append(f'font-weight="{weight}"')
    if mono:
        attrs.append(f'font-family="{MONO}"')
    if anchor != "start":
        attrs.append(f'text-anchor="{anchor}"')
    if opacity != 1.0:
        attrs.append(f'opacity="{opacity:g}"')
    if spacing:
        attrs.append(f'letter-spacing="{spacing:g}"')
    return f"<text {' '.join(attrs)}>{esc(value)}</text>"


def lines(
    x: float,
    first_baseline: float,
    rows: list[str],
    *,
    size: float = 11.2,
    fill: str = MUTED,
    lh: float = 15.4,
    mono: bool = False,
    weight: int = 400,
) -> str:
    return "".join(
        t(x, first_baseline + i * lh, row, size=size, fill=fill, mono=mono, weight=weight)
        for i, row in enumerate(rows)
    )


def rect(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    fill: str = PANEL,
    stroke: str = BORDER,
    rx: float = 12,
    sw: float = 1.2,
    opacity: float | None = None,
    dash: str | None = None,
) -> str:
    extra = ""
    if opacity is not None:
        extra += f' fill-opacity="{opacity:g}"'
    if dash:
        extra += f' stroke-dasharray="{dash}"'
    if stroke == "none":
        return f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{rx:g}" fill="{fill}"{extra}/>'
    return (
        f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{rx:g}" fill="{fill}" '
        f'stroke="{stroke}" stroke-width="{sw:g}"{extra}/>'
    )


def arrow(
    d: str,
    *,
    color: str = MUTED,
    marker: str = "muted",
    width: float = 1.7,
    dash: str | None = None,
) -> str:
    extra = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width:g}" '
        f'stroke-linecap="round" stroke-linejoin="round"{extra} marker-end="url(#ar-{marker})"/>'
    )


def chip(
    x: float,
    y: float,
    label: str,
    *,
    color: str = BLUE,
    size: float = 10.8,
    h: float = 23,
    mono: bool = True,
    fill_opacity: float = 0.12,
) -> tuple[str, float]:
    w = len(label) * size * (0.61 if mono else 0.56) + 22
    body = rect(x, y, w, h, fill=color, stroke=color, rx=h / 2, sw=1, opacity=fill_opacity)
    body += t(x + w / 2, y + h / 2 + size * 0.36, label, size=size, fill=color, mono=mono, anchor="middle")
    return body, w


def card(
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    body: list[str] = (),  # noqa: B006 - read-only default
    *,
    accent: str = BLUE,
    fill: str = PANEL,
    stroke: str = BORDER,
    title_size: float = 13.2,
    body_size: float = 11.2,
    lh: float = 15.4,
    mono_title: bool = False,
    title_fill: str = TEXT,
    body_fill: str = MUTED,
    body_weight: int = 400,
    badge: str | None = None,
    badge_color: str = MUTED,
    dash: str | None = None,
) -> str:
    parts = [rect(x, y, w, h, fill=fill, stroke=stroke, dash=dash)]
    parts.append(rect(x + 1.5, y + 12, 3.2, min(22, max(14, h - 24)), fill=accent, stroke="none", rx=1.6))
    title_y = y + 23
    parts.append(t(x + 16, title_y, title, size=title_size, weight=650, fill=title_fill, mono=mono_title))
    if badge:
        bw = len(badge) * 9.0 * 0.62 + 18
        parts.append(rect(x + w - bw - 12, y + 9, bw, 19, fill=badge_color, stroke="none", rx=9.5, opacity=0.16))
        parts.append(t(x + w - bw / 2 - 12, y + 22.5, badge, size=9.2, fill=badge_color, anchor="middle", weight=600))
    if body:
        parts.append(lines(x + 16, title_y + 19, body, size=body_size, fill=body_fill, lh=lh, weight=body_weight))
    return "".join(parts)


def step_badge(x: float, y: float, n: str, *, color: str = BLUE, r: float = 15) -> str:
    return (
        f'<circle cx="{x + r:g}" cy="{y + r:g}" r="{r:g}" fill="{color}" fill-opacity="0.16" stroke="{color}" stroke-width="1.2"/>'
        + t(x + r, y + r + 4.4, n, size=12, fill=color, weight=700, anchor="middle")
    )


def arrow_label(x: float, y: float, label: str, *, size: float = 10.2, fill: str = DIM) -> str:
    w = len(label) * size * 0.56 + 12
    return (
        rect(x - w / 2, y - size - 2, w, size + 7, fill=BG, stroke="none", rx=4, opacity=0.88)
        + t(x, y, label, size=size, fill=fill, anchor="middle")
    )


def elbowed_v(x: float, y1: float, y2: float, *, label: str | None = None, color: str = MUTED, marker: str = "muted") -> str:
    out = arrow(f"M{x:g} {y1:g} V{y2 - 2:g}", color=color, marker=marker)
    if label:
        out += arrow_label(x + 14 + len(label) * 2.9, (y1 + y2) / 2 + 4, label)
    return out


def doc(width: int, height: int, title: str, desc: str, body: str) -> str:
    marks = []
    for name, color in MARKER_COLORS.items():
        marks.append(
            f'<marker id="ar-{name}" viewBox="0 0 10 10" refX="8.6" refY="5" markerWidth="7.5" markerHeight="7.5" '
            f'orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" fill="{color}"/></marker>'
        )
    defs = "".join(marks)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-labelledby="{_slug(title)}-title {_slug(title)}-desc" font-family="{SANS}">\n'
        f'<title id="{_slug(title)}-title">{esc(title)}</title>\n'
        f'<desc id="{_slug(title)}-desc">{esc(desc)}</desc>\n'
        f"<defs>{defs}</defs>\n"
        f'<rect width="{width}" height="{height}" rx="18" fill="{BG}"/>\n'
        f"{body}\n</svg>\n"
    )


def _slug(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in value).strip("-")[:40]


def header(width: int, title: str, subtitle: str) -> str:
    out = [t(40, 52, title, size=26, weight=700, fill=TEXT)]
    out.append(t(40, 78, subtitle, size=12.6, fill=MUTED))
    # subtle top accent rule
    out.append(f'<rect x="40" y="92" width="{width - 80}" height="1" fill="{BORDER}"/>')
    return "".join(out)


# --- 1. architecture ------------------------------------------------------------


def architecture() -> str:
    W, H = 1280, 1280
    parts: list[str] = [header(
        W,
        "How WebLens works: one governed path from request to evidence",
        "MCP tool, dashboard action, CLI read or background goal - every path enters the same runtime, and policy lives in code, not in prompts.",
    )]
    mx = 36
    cw = W - 2 * mx  # 1208

    # --- clients -----------------------------------------------------------------
    y0, h0 = 108, 74
    gw = (cw - 2 * 16) / 3
    clients = [
        ("MCP client or local LLM", "POST /mcp · core: 4 tools · full adds 30 browser_* tools", BLUE),
        ("Operator in the dashboard", "GET /browser · live activity feed, approvals, session watch, screenshot", TEAL),
        ("CLI, one-shot", "weblens page URL --view markdown --backend native|devtools|cdp|chromium", PURPLE),
    ]
    for i, (title, sub, color) in enumerate(clients):
        cx = mx + i * (gw + 16)
        parts.append(card(cx, y0, gw, h0, title, [sub], accent=color, body_size=10.6, body_fill=DIM, title_size=13))
        # converge into the entry gate: straight down into the gate bar
        cx_mid = cx + gw / 2
        parts.append(arrow(f"M{cx_mid:g} {y0 + h0:g} V{y0 + h0 + 22:g}", color=color, marker={BLUE: "blue", TEAL: "teal", PURPLE: "purple"}[color]))

    # --- 1. entry gate -----------------------------------------------------------
    y1, h1 = 204, 66
    parts.append(rect(mx, y1, cw, h1, fill=PANEL2, stroke=BORDER))
    parts.append(t(mx + 18, y1 + 26, "1 · Entry gate — who is calling?", size=13, weight=650, fill=TEXT))
    chips_1 = [
        ("API key → tenant", BLUE),
        ("MCP bearer token", BLUE),
        ("dashboard: cookie · Host · Origin · CSRF", TEAL),
        ("CLI: local process, same runtime", PURPLE),
    ]
    cx = mx + 400
    for label, color in chips_1:
        body, w = chip(cx, y1 + 15, label, color=color, size=10.5, h=25)
        parts.append(body)
        cx += w + 10
    parts.append(t(mx + 18, y1 + 48, "The tenant is resolved from the credential, never read from the request body.", size=10.6, fill=DIM))

    # --- 2. runtime container ----------------------------------------------------
    y2, h2 = 306, 322
    parts.append(arrow_label(W / 2, y1 + h1 + 24, "authenticated tenant", size=10.4))
    parts.append(arrow(f"M{W/2:g} {y1 + h1:g} V{y2 - 2:g}", color=BLUE, marker="blue"))
    parts.append(rect(mx, y2, cw, h2, fill="#111923", stroke=BLUE, sw=1.4))
    parts.append(t(mx + 20, y2 + 30, "2 · BrowserRuntime — the only component that may touch an engine", size=14.2, weight=700, fill=TEXT))
    parts.append(t(mx + 20, y2 + 50, "One policy surface. A tool argument can never switch a boundary off; the whole surface is exercised by a deterministic fake engine.", size=11, fill=MUTED))

    inner_x = mx + 20
    inner_w = cw - 40
    g2 = 18
    w2 = (inner_w - 2 * g2) / 3
    cells = [
        ("Tenant + lease", ["Session belongs to one tenant; every call", "presents a 256-bit lease.", "session_id alone is useless."], BLUE),
        ("Allowlist + egress", ["Domains pinned at session create.", "Redirects re-checked; each host resolved", "and validated before a socket opens."], TEAL),
        ("Budgets", ["Navigations · actions · typed bytes ·", "page text. Exhaustion is a hard error,", "never a silent truncation."], PURPLE),
        ("Approval gate", ["Click, submit, check or sensitive type →", "waiting_approval: one-use approval_id,", "action_hash and expiry. Nothing sent yet."], AMBER),
        ("Freshness", ["Prepared actions bind a document", "generation. Navigation, DOM drift or", "handoff makes them stale."], PINK),
        ("Verification", ["Success needs an observed post-condition.", "Only three verdicts: ok · unverified ·", "blocked. Unobserved is never success."], GREEN),
    ]
    cy0 = y2 + 68
    ch = 112
    for i, (title, body, color) in enumerate(cells):
        col = i % 3
        row = i // 3
        cx = inner_x + col * (w2 + g2)
        cy = cy0 + row * (ch + 14)
        parts.append(card(cx, cy, w2, ch, title, body, accent=color, fill=PANEL, body_size=10.8, lh=15.2, title_size=12.8))

    # --- 3. at the wire ----------------------------------------------------------
    y3, h3 = 666, 124
    parts.append(arrow_label(W / 2, y2 + h2 + 24, "policy-cleared call", size=10.4))
    parts.append(arrow(f"M{W/2:g} {y2 + h2:g} V{y3 - 2:g}", color=BLUE, marker="blue"))
    parts.append(rect(mx, y3, cw, h3, fill=PANEL2, stroke=BORDER))
    parts.append(t(mx + 18, y3 + 26, "3 · At the wire — checked again where the bytes move", size=13, weight=650, fill=TEXT))
    g3 = 14
    w3 = (cw - 32 - 3 * g3) / 4
    wire = [
        ("URL + SSRF egress", ["Odd IPv4 spellings, localhost.,", "credentials and private ranges", "are refused before resolving."], RED),
        ("Redirect re-check", ["The final URL after redirects must", "still be on the session allowlist,", "or browser_domain_blocked."], AMBER),
        ("Challenge → blocked", ["A bot wall returns semantic_status", "blocked with an empty view.", "Never solved, never retried around."], RED),
        ("Adblock (optional)", ["Network rules plus a cosmetic sheet,", "built from local filter lists only.", "Injected styles are stripped from reads."], TEAL),
    ]
    for i, (title, body, color) in enumerate(wire):
        cx = mx + 16 + i * (w3 + g3)
        parts.append(card(cx, y3 + 40, w3, 76, title, body, accent=color, fill=PANEL, body_size=9.6, lh=12.6, title_size=11.4, title_fill=color))

    # --- 4. engines --------------------------------------------------------------
    y4, h4 = 818, 124
    parts.append(arrow_label(W / 2, y3 + h3 + 24, "one adapter boundary · one isolated context per session", size=10.4))
    parts.append(arrow(f"M{W/2:g} {y3 + h3:g} V{y4 - 2:g}", color=BLUE, marker="blue"))
    parts.append(rect(mx, y4, cw, h4, fill=PANEL2, stroke=BORDER))
    parts.append(t(mx + 18, y4 + 26, "4 · Engines behind one adapter — pick per deployment, same policy", size=13, weight=650, fill=TEXT))
    engines = [
        ("native", ["WebLens' static HTTP + lxml reader;", "no JavaScript, no browser process."], GREEN),
        ("devtools", ["WebLens' own stdlib CDP engine;", "local Chrome / Edge; no Playwright, no Node."], TEAL),
        ("cdp", ["Attach to an external browser", "loopback debugging port."], PURPLE),
        ("chromium", ["Playwright-launched headless", "Chromium (the default backend)."], BLUE),
    ]
    for i, (title, body, color) in enumerate(engines):
        cx = mx + 16 + i * (w3 + g3)
        badge = "default" if title == "chromium" else None
        parts.append(card(cx, y4 + 40, w3, 76, title, body, accent=color, fill=PANEL, body_size=9.6, lh=12.6, title_size=11.6, mono_title=True, title_fill=color, badge=badge, badge_color=color))

    # --- 5. three outputs --------------------------------------------------------
    y5, h5 = 976, 132
    parts.append(arrow_label(W / 2, y4 + h4 + 20, "HTML + live observation", size=10.4))
    g5 = 16
    w5 = (cw - 2 * g5) / 3
    paths = [
        ("Read views (bounded)", [
            "markdown · links · tables (JSON/CSV) · metadata",
            "forms · tree · structured data · html",
            "One cached parse; max_chars / limit caps.",
            "The same landing + challenge checks on every view.",
        ], BLUE),
        ("Schema extract", [
            "A CSS schema of containers and fields",
            "returns typed records with a count.",
            "No page JavaScript, no LLM call, bounded",
            "by limit and max_chars.",
        ], TEAL),
        ("Actions (governed)", [
            "prepare → approval → execute → verify.",
            "click · type · select · press · scroll · wait,",
            "plus evaluate only when explicitly enabled.",
            "Snapshot refs resolve to real selectors.",
        ], AMBER),
    ]
    for i, (title, body, color) in enumerate(paths):
        cx = mx + i * (w5 + g5)
        parts.append(arrow(f"M{cx + w5 / 2:g} {y4 + h4:g} V{y5 - 2:g}", color=color, marker={BLUE: "blue", TEAL: "teal", AMBER: "amber"}[color]))
        parts.append(card(cx, y5, w5, h5, title, body, accent=color, fill=PANEL, body_size=10.8, lh=15.6, title_size=13))

    # --- 6. evidence -------------------------------------------------------------
    y6, h6 = 1142, 100
    parts.append(arrow_label(W / 2, y5 + h5 + 20, "every answer carries evidence", size=10.4))
    parts.append(arrow(f"M{W/2:g} {y5 + h5:g} V{y6 - 2:g}", color=GREEN, marker="green"))
    parts.append(rect(mx, y6, cw, h6, fill="#101d17", stroke=GREEN, sw=1.3))
    parts.append(t(mx + 18, y6 + 26, "5 · What comes back to the caller", size=13, weight=650, fill=TEXT))
    ev_rows = [
        [
            ("semantic_status: ok | unverified | blocked", GREEN),
            ("evidence[] + document_id / generation", BLUE),
            ("warnings: prompt-injection signals (advisory)", AMBER),
        ],
        [
            ("secret values redacted, never returned", RED),
            ("max_chars bounds + task journal + activity feed", TEAL),
        ],
    ]
    for row_i, row in enumerate(ev_rows):
        cx = mx + 300
        cy = y6 + 36 + row_i * 30
        for label, color in row:
            body, w = chip(cx, cy, label, color=color, size=10.3, h=24)
            parts.append(body)
            cx += w + 9

    # footer note
    parts.append(t(mx, H - 16, "Challenge pages are never solved or bypassed. Filter lists are local files only. Benchmark figures in this README are fixture measurements, not claims about every site.", size=10.2, fill=DIM))
    return doc(W, H, "How WebLens works", "Layered flow: clients reach an entry gate, the governed BrowserRuntime, wire policy checks, one of four engine backends, bounded read views, schema extraction or governed actions, and an evidence-bearing response.", "".join(parts))


# --- 2. read pipeline -----------------------------------------------------------


def read_pipeline() -> str:
    W, H = 1280, 700
    parts: list[str] = [header(
        W,
        "One read, one parse: from URL to a bounded view",
        "Every read view (markdown, links, tables, metadata, forms, tree, structured data, html) shares the same landing and challenge checks and one cached parse.",
    )]
    mx = 36
    cw = W - 2 * mx
    gap = 22
    w = (cw - 3 * gap) / 4  # 285.5
    col_x = [mx + i * (w + gap) for i in range(4)]
    col_mid = [x + w / 2 for x in col_x]

    ch = 168
    row1_y = 112
    steps1 = [
        ("1 · URL in", [
            "Session allowlist + SSRF policy.",
            "DNS is resolved and validated once;",
            "private, loopback and metadata ranges",
            "are refused unless explicitly allowed.",
        ], BLUE),
        ("2 · Fetch or navigate", [
            "The chosen engine loads the page in an",
            "isolated session context: headless,",
            "no window, no focus, no downloads,",
            "no service workers.",
        ], TEAL),
        ("3 · Landing check", [
            "After redirects, the final URL must",
            "still be on the session allowlist.",
            "A jump to an unnamed host fails as",
            "browser_domain_blocked.",
        ], AMBER),
        ("4 · Challenge prefilter", [
            "_may_be_challenge runs first; a bot",
            "wall short-circuits the read to",
            "status: blocked with an empty view.",
            "Never solved, never worked around.",
        ], RED),
    ]
    for i, (title, body, color) in enumerate(steps1):
        parts.append(card(col_x[i], row1_y, w, ch, title, body, accent=color, body_size=10.7, lh=15.4, title_size=13))
        if i < 3:
            x1 = col_x[i] + w + 2
            x2 = col_x[i + 1] - 2
            parts.append(arrow(f"M{x1:g} {row1_y + ch / 2:g} H{x2:g}", color=color, marker={BLUE: "blue", TEAL: "teal", AMBER: "amber"}[color]))

    # vertical connector from step 4 down to step 5 (same column)
    row2_y = row1_y + ch + 46
    parts.append(arrow(f"M{col_mid[3]:g} {row1_y + ch:g} V{row2_y - 2:g}", color=RED, marker="red"))
    parts.append(arrow_label(col_mid[3], row1_y + ch + 24, "page loaded", size=10.2))

    steps2 = [
        (col_x[3], "5 · Capture HTML", [
            "Read the live document and strip",
            "WebLens' own injected cosmetic",
            "<style> so the page itself is parsed.",
            "Bound the input by max_chars.",
        ], BLUE),
        (col_x[2], "6 · One cached parse", [
            "parse_document() is shared by",
            "markdown and the other views: an LRU",
            "of 3 documents / 1,000,000 chars.",
            "CSS → XPath is memoized.",
        ], TEAL),
        (col_x[1], "7 · Build the view", [
            "markdown · links · metadata · tables",
            "(JSON/CSV) · forms · tree · structured",
            "data · html - selector-scoped where",
            "supported, hidden nodes excluded.",
        ], PURPLE),
        (col_x[0], "8 · Bounded response", [
            "status · url · title · counts,",
            "truncated · chars / total_chars.",
            "Same status: blocked path for every",
            "view. Outputs capped by max_chars.",
        ], GREEN),
    ]
    for col, title, body, color in steps2:
        parts.append(card(col, row2_y, w, ch, title, body, accent=color, body_size=10.7, lh=15.4, title_size=13))
    # row 2 flows right -> left
    for i in (0, 1, 2):
        # from card i+1 (right) to card i (left)
        x_from = col_x[i + 1] - 2
        x_to = col_x[i] + w + 2
        mid_y = row2_y + ch / 2
        color = [GREEN, PURPLE, TEAL, BLUE][i + 1]
        marker = {GREEN: "green", PURPLE: "purple", TEAL: "teal", BLUE: "blue"}[color]
        parts.append(arrow(f"M{x_from:g} {mid_y:g} H{x_to:g}", color=color, marker=marker))

    # --- why repeats are fast ----------------------------------------------------
    y3 = row2_y + ch + 34
    h3 = 126
    parts.append(rect(mx, y3, cw, h3, fill=PANEL2, stroke=BORDER))
    parts.append(t(mx + 18, y3 + 27, "Why the second read is cheap — and where the limits are", size=13, weight=650, fill=TEXT))
    g = 12
    wsub = (cw - 32 - 3 * g) / 4
    notes = [
        ("Shared parse cache", ["One lxml parse per document,", "reused by every view until", "the generation changes."], TEAL),
        ("Title-only probe", ["observe_document returns the URL,", "title and challenge verdict without", "building reader text or a snapshot."], BLUE),
        ("Memoized selectors", ["CSS → XPath conversions are", "cached (lru_cache, 256 entries)", "across views and calls."], PURPLE),
        ("Bounded by design", ["max_chars, limit and max_rows", "cap every payload; truncation", "is reported, never silent."], AMBER),
    ]
    for i, (title, body, color) in enumerate(notes):
        cx = mx + 16 + i * (wsub + g)
        parts.append(card(cx, y3 + 44, wsub, 72, title, body, accent=color, fill=PANEL, body_size=9.5, lh=12.5, title_size=11.2, title_fill=color))

    parts.append(t(mx, H - 16, "Benchmark numbers for these caches are in the Benchmark section: a local fixture on one machine, repeated runs - not a claim about every website on the internet.", size=10.2, fill=DIM))
    return doc(W, H, "WebLens read pipeline", "Four-step flow across the top (URL in, fetch, landing check, challenge prefilter), then right to left across the bottom: capture HTML, one cached parse, build the view, bounded response.", "".join(parts))


# --- 3. action lifecycle --------------------------------------------------------


def action_lifecycle() -> str:
    W, H = 1280, 806
    parts: list[str] = [header(
        W,
        "Prepare → approve → execute → verify",
        "No consequential action is dispatched on a model's say-so: every dispatch is bound, single-use, and judged only by an observed post-condition.",
    )]
    mx = 36
    cw = W - 2 * mx
    gap = 42
    w = (cw - 3 * gap) / 4  # 270.5
    col_x = [mx + i * (w + gap) for i in range(4)]
    y1, h1 = 112, 246
    stages = [
        ("1 · PREPARE", "browser_action_prepare", [
            "kind + node (+ value, verification)",
            "Snapshot ref e3 → a real CSS selector",
            "",
            "Read-only → status: prepared",
            "Mutating / sensitive / verified →",
            "status: waiting_approval, with:",
        ], BLUE, ["action_hash", "approval_id", "expiry"]),
        ("2 · APPROVE", "A person or policy decides", [
            "The dashboard shows the exact staged",
            "action: kind · node · URL · seconds left.",
            "",
            "Approve from /browser, or call",
            "browser_action_execute with the exact",
            "approval_id + action_hash pair.",
        ], AMBER, ["one ticket = one dispatch"]),
        ("3 · EXECUTE", "browser_action_execute", [
            "Constant-time hash compare; the ticket",
            "is consumed atomically before dispatch.",
            "",
            "Refused without dispatch when: expired,",
            "replayed, wrong hash, stale generation,",
            "closed session or an active handoff.",
        ], PURPLE, ["dispatched: true | false"]),
        ("4 · VERIFY", "Observe, then judge", [
            "A fresh observation is checked against",
            "the predicate: text_contains,",
            "url_contains or selector_present.",
            "",
            "Transport success never counts as",
            "semantic success. Only three verdicts:",
        ], GREEN, ["ok", "unverified", "blocked"]),
    ]
    for i, (tag, title, body, color, chips) in enumerate(stages):
        cx = col_x[i]
        parts.append(rect(cx, y1, w, h1, fill=PANEL, stroke=BORDER))
        parts.append(rect(cx + 1.5, y1 + 12, 3.2, 22, fill=color, stroke="none", rx=1.6))
        parts.append(t(cx + 16, y1 + 24, tag, size=10.4, weight=700, fill=color, spacing=1.1))
        parts.append(t(cx + 16, y1 + 48, title, size=13.2, weight=650, fill=TEXT, mono=title in ("browser_action_prepare", "browser_action_execute")))
        parts.append(lines(cx + 16, y1 + 70, body, size=10.8, fill=MUTED, lh=15.4))
        # chips wrap into as many rows as needed, anchored to the card bottom
        chip_rows: list[list[tuple[str, float]]] = []
        for label in chips:
            cwid = len(label) * 10.0 * 0.61 + 22
            if chip_rows and sum(w_ for _, w_ in chip_rows[-1]) + 7 * len(chip_rows[-1]) + cwid <= w - 28:
                chip_rows[-1].append((label, cwid))
            else:
                chip_rows.append([(label, cwid)])
        rows_h = len(chip_rows) * 23 + (len(chip_rows) - 1) * 5
        ccy = y1 + h1 - 14 - rows_h
        for row in chip_rows:
            ccx = cx + 16
            for label, cwid in row:
                cb, _ = chip(ccx, ccy, label, color=color, size=10.0, h=23)
                parts.append(cb)
                ccx += cwid + 7
            ccy += 28
        if i < 3:
            x1 = cx + w + 4
            x2 = col_x[i + 1] - 4
            parts.append(arrow(f"M{x1:g} {y1 + h1 / 2:g} H{x2:g}", color=color, marker={BLUE: "blue", AMBER: "amber", PURPLE: "purple"}[color]))
            if i == 0:
                parts.append(t((x1 + x2) / 2, y1 + h1 / 2 - 10, "ticket", size=9.4, fill=DIM, anchor="middle"))
            if i == 1:
                parts.append(t((x1 + x2) / 2, y1 + h1 / 2 - 10, "go", size=9.4, fill=DIM, anchor="middle"))
            if i == 2:
                parts.append(t((x1 + x2) / 2, y1 + h1 / 2 - 10, "observe", size=9.4, fill=DIM, anchor="middle"))

    # --- verdicts ----------------------------------------------------------------
    yv, hv = 414, 196
    parts.append(arrow_label(W / 2, y1 + h1 + 34, "post-condition evaluated on a fresh observation", size=10.4))
    parts.append(arrow(f"M{W/2:g} {y1 + h1:g} V{yv - 10:g}", color=GREEN, marker="green"))
    vg = 16
    vw = (cw - 2 * vg) / 3
    verdicts = [
        ("ok", GREEN, [
            "Dispatched and the post-condition",
            "was observed on a fresh read.",
        ], [
            "verified: true, semantic_status: \"ok\"",
            "Real evidence line from the demo run:",
        ], "verified=text_contains='Order A7-2041 shipped'=hit"),
        ("unverified", AMBER, [
            "Dispatched; nothing proved it worked.",
            "Treat as unknown, not success.",
        ], [
            "verified: false, semantic_status: \"unverified\"",
            "Re-observe, add a deterministic predicate,",
        ], "or hand off to a person - never assume ok."),
        ("blocked", RED, [
            "A bot wall or challenge was detected.",
            "That is not success.",
        ], [
            "semantic_status: \"blocked\" - not success.",
            "Nothing to retry around: report it and",
        ], "stop; solving challenges is out of scope."),
    ]
    for i, (name, color, lead, extra, tail) in enumerate(verdicts):
        vx = mx + i * (vw + vg)
        parts.append(rect(vx, yv, vw, hv, fill=PANEL, stroke=color, sw=1.4))
        parts.append(t(vx + 18, yv + 34, name, size=17, weight=700, fill=color, mono=True))
        parts.append(lines(vx + 18, yv + 60, lead, size=11, fill=TEXT, lh=16))
        parts.append(lines(vx + 18, yv + 100, extra, size=10.4, fill=MUTED, lh=15))
        parts.append(rect(vx + 16, yv + hv - 42, vw - 32, 28, fill=BG, stroke=BORDER, rx=7))
        mono_size = 9.4 if len(tail) > 42 else 10.2
        parts.append(t(vx + 24, yv + hv - 24, tail, size=mono_size, fill=color, mono=True))

    # --- refusals / side notes ---------------------------------------------------
    yn, hn = 644, 112
    g = 14
    nw = (cw - 2 * g) / 3
    notes = [
        ("Refused before dispatch", [
            "Expired ticket, replay, wrong action_hash,",
            "stale document generation, closed session",
            "or handoff → a clear error, no dispatch.",
        ], RED),
        ("Sensitive values stay server-side", [
            "A sensitive type preview carries value_length",
            "only; the value is held until dispatch and",
            "never appears in evidence or logs.",
        ], AMBER),
        ("The journal keeps metadata only", [
            "Crash recovery records secret-free steps:",
            "no leases, approval ids, typed values, or",
            "page text. A restart marks effects uncertain.",
        ], TEAL),
    ]
    for i, (title, body, color) in enumerate(notes):
        nx = mx + i * (nw + g)
        parts.append(card(nx, yn, nw, hn, title, body, accent=color, fill=PANEL2, body_size=10.1, lh=14.6, title_size=12, title_fill=color))

    parts.append(t(mx, H - 16, "browser_act runs read-only kinds (scroll, hover, wait, back, forward, reload, read) immediately; click, submit, check and evaluate always need a ticket, and a dispatch with no predicate is reported unverified, never ok.", size=10.2, fill=DIM))
    return doc(W, H, "WebLens action lifecycle", "Four stages: prepare returns a hashed, expiring ticket; a human or policy approves; execute consumes the single-use ticket and dispatches; verify judges a fresh observation into ok, unverified or blocked.", "".join(parts))


# --- entry point ----------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="", help="output folder (default: <repo>/docs/assets)")
    args = parser.parse_args()
    out = Path(args.out) if args.out else Path(__file__).resolve().parents[2] / "docs" / "assets"
    out.mkdir(parents=True, exist_ok=True)
    outputs = {
        "architecture.svg": architecture(),
        "read-pipeline.svg": read_pipeline(),
        "action-lifecycle.svg": action_lifecycle(),
    }
    for name, content in outputs.items():
        (out / name).write_text(content, encoding="utf-8")
        print(f"wrote {out / name} ({len(content)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
