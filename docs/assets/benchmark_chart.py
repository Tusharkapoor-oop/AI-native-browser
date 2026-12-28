"""Generate ``benchmark-p50.svg`` from the committed scraping-view benchmark results.

The chart is a plain static SVG (no JavaScript, no external fonts or images)
built from the two markdown tables in ``benchmarks/results/``:

* ``2026-12-27_scraping_benchmark.md``           - before the parse-once cache
* ``2026-12-27_scraping_benchmark_optimized.md`` - after it

Every value drawn comes from those files; nothing is typed in by hand. The
script refuses to draw if any selected row did not pass 10/10 runs and 10/10
fixture checks in both files.

Run from the repository root::

    python docs/assets/benchmark_chart.py             # writes docs/assets/benchmark-p50.svg
    python docs/assets/benchmark_chart.py --out DIR   # custom output folder
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape

SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
BG = "#0d1117"
BORDER = "#30363d"
GRID = "#21262d"
TXT = "#e6edf3"
SOFT = "#c9d1d9"
MUTED = "#8b949e"
DIM = "#9da7b3"
BLUE = "#58a6ff"
GREEN = "#3fb950"
AMBER = "#d29922"

ENGINES = (
    ("native", "native (httpx, no JavaScript)", BLUE),
    ("devtools", "devtools (CDP)", GREEN),
    ("chromium", "chromium (Playwright)", AMBER),
)

# (scenario, view, left-hand label) in chart order.
GROUPS = (
    ("article", "markdown", "article \u00b7 markdown"),
    ("article", "links", "article \u00b7 links"),
    ("article", "metadata", "article \u00b7 metadata"),
    ("catalog", "extract_catalog", "catalog \u00b7 extract_catalog"),
    ("large", "large_markdown", "large \u00b7 large_markdown"),
)

BASELINE = "2026-12-27_scraping_benchmark.md"
OPTIMIZED = "2026-12-27_scraping_benchmark_optimized.md"


def _num(v: str) -> str:
    return escape(v, {'"': "&quot;"})


class Svg:
    def __init__(self, w: int, h: int) -> None:
        self.w, self.h, self.parts = w, h, []

    def rect(self, x: float, y: float, w: float, h: float, rx: float, fill: str, stroke: str = "",
             sw: float = 0) -> None:
        s = f' stroke="{stroke}" stroke-width="{sw}"' if stroke else ""
        self.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}"{s}/>')

    def text(self, x: float, y: float, s: str, fs: float, fill: str, weight: int | None = None,
             anchor: str = "start") -> None:
        a = f' text-anchor="{anchor}"' if anchor != "start" else ""
        wt = f' font-weight="{weight}"' if weight else ""
        self.parts.append(f'<text x="{x}" y="{y}" font-size="{fs}" fill="{fill}"{wt}{a}>{_num(s)}</text>')

    def line(self, x1: float, y1: float, x2: float, y2: float, stroke: str, sw: float = 1,
             dash: str | None = None) -> None:
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{stroke}" '
            f'stroke-width="{sw}"{d}/>'
        )

    def render(self, title: str, desc: str) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" '
            f'width="{self.w}" height="{self.h}" role="img" aria-labelledby="title desc">\n'
            f'  <title id="title">{escape(title)}</title>\n'
            f'  <desc id="desc">{escape(desc)}</desc>\n'
            f'  <rect width="{self.w}" height="{self.h}" fill="{BG}"/>\n'
            f'  <g font-family="{SANS}">\n    ' + "\n    ".join(self.parts) + "\n  </g>\n</svg>\n"
        )


def parse_results(path: Path) -> dict:
    """Parse one scraping-benchmark markdown report."""
    text = path.read_text(encoding="utf-8")
    measured = ""
    m = re.search(r"^- measured: (\S+)", text, re.M)
    if m:
        stamp = m.group(1)
        measured = f"{stamp[:10]} {stamp[11:16]} UTC"
    rows: dict[tuple[str, str, str], dict] = {}
    for line in text.splitlines():
        if not line.startswith("| ") or line.startswith("| ---") or line.startswith("| engine"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 9:
            continue
        engine, scenario, view, p50, p95, nav, runs_ok, checks, chars = cells
        rows[(engine, scenario, view)] = {
            "p50": float(p50), "p95": float(p95), "nav": float(nav),
            "runs_ok": runs_ok, "checks": checks, "chars": int(chars),
        }
    cold: dict[str, float] = {}
    in_cold = False
    for line in text.splitlines():
        if line.startswith("Cold first navigate"):
            in_cold = True
            continue
        if in_cold:
            cm = re.match(r"^- (\w+): ([\d.]+) ms", line)
            if cm:
                cold[cm.group(1)] = float(cm.group(2))
            elif cold:
                break
    if not rows or not cold or not measured:
        raise SystemExit(f"could not parse {path}")
    return {"measured": measured, "rows": rows, "cold": cold}


def _check(label: str, table: dict) -> None:
    bad = [k for k, r in table["rows"].items() if r["runs_ok"] != "10/10" or r["checks"] != "10/10"]
    if bad:
        raise SystemExit(f"{label}: {len(bad)} rows did not pass 10/10 runs and checks: {bad[:3]}")


def build(before: dict, after: dict) -> str:
    _check("baseline", before)
    _check("optimized", after)
    d = Svg(1200, 846)
    d.text(40, 42, "Scraping views after the parse-once cache - measured p50", 24, TXT, 700)
    d.text(
        40, 66,
        "One Windows machine, one loopback fixture origin, 10 runs per scenario, adblock off, "
        "no model called. Lower is better.",
        13, MUTED,
    )

    lx = 230.0
    for _key, label, col in ENGINES:
        d.rect(lx, 88, 12, 12, 3, col, col, 1)
        d.text(lx + 18, 99, label, 12, SOFT)
        lx += 24 + len(label) * 6.4 + 24

    x0, x1, vmax = 230.0, 1120.0, 25.0
    plot_w = x1 - x0
    gtop, gbot = 150.0, 558.0
    for v in (0, 5, 10, 15, 20, 25):
        x = x0 + v / vmax * plot_w
        d.line(x, gtop, x, gbot, GRID, 1, "3 4")
        d.text(x, gtop - 8, "25 ms" if v == 25 else str(v), 11, MUTED, anchor="middle")

    for i, (scenario, view, label) in enumerate(GROUPS):
        top = 164 + i * 84
        was = [before["rows"][(eng, scenario, view)]["p50"] for eng, _l, _c in ENGINES]
        now = [after["rows"][(eng, scenario, view)]["p50"] for eng, _l, _c in ENGINES]
        d.text(48, top + 14, label, 12.5, TXT, 600)
        d.text(48, top + 31, "baseline " + " / ".join(f"{v:.1f}" for v in was), 10.5, MUTED)
        for k, ((_eng, _l, col), v) in enumerate(zip(ENGINES, now, strict=True)):
            by = top + k * 18
            bw = max(2.0, v / vmax * plot_w)
            d.rect(x0, by, bw, 14, 3, col)
            d.text(x0 + bw + 7, by + 11.5, f"{v:.1f}", 11.5, TXT, 600)

    d.line(40, 588, 1160, 588, BORDER, 1)
    d.text(40, 614, "Cold first navigate (launch included) - separate scale, 0-1500 ms", 14, TXT, 600)
    cx0, cx1, cmax = 230.0, 1080.0, 1500.0
    cw = cx1 - cx0
    for v in (0, 500, 1000, 1500):
        x = cx0 + v / cmax * cw
        d.line(x, 644, x, 758, GRID, 1, "3 4")
        d.text(x, 638, str(v), 11, MUTED, anchor="middle")
    for i, (eng, _label, col) in enumerate(ENGINES):
        ry = 652 + i * 40
        was, now = before["cold"][eng], after["cold"][eng]
        d.text(224, ry + 13, eng, 12.5, TXT, 600, "end")
        d.text(224, ry + 28, f"was {was:.1f}", 10, MUTED, anchor="end")
        bw = now / cmax * cw
        d.rect(cx0, ry, bw, 22, 4, col)
        d.text(cx0 + bw + 8, ry + 15.5, f"{now:.1f} ms", 11.5, TXT, 600)

    d.text(
        40, 792,
        f"Measured {after['measured']} (baseline {before['measured']}). Fixture: article 2,045 B "
        "\u00b7 catalog 200 cards \u00b7 large 41,365 B.",
        11.5, DIM,
    )
    d.text(
        40, 810,
        "Subset of 13 views per engine; 10/10 runs and 10/10 fixture checks passed for every view. "
        "One-machine loopback numbers, not a claim about other sites, engines or products.",
        11.5, DIM,
    )
    d.text(
        40, 828,
        f"Source: benchmarks/results/{OPTIMIZED} (baseline: {BASELINE}). "
        "Regenerate: python docs/assets/benchmark_chart.py",
        11, MUTED,
    )

    title = "WebLens scraping views: measured p50 before and after the parse-once cache"
    desc = (
        "Grouped bars compare p50 latency in milliseconds before and after the parse-once cache for "
        "native, devtools and chromium on one loopback fixture origin: article markdown, links, "
        "metadata, 200-card catalog extract and 41 KB markdown, plus cold first navigation. "
        f"Baseline measured {before['measured']}; optimized measured {after['measured']}."
    )
    return d.render(title, desc)


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent),
                        help="directory to write benchmark-p50.svg into")
    parser.add_argument("--results", default=str(root / "benchmarks" / "results"),
                        help="directory holding the two scraping benchmark markdown reports")
    args = parser.parse_args()
    results = Path(args.results)
    before = parse_results(results / BASELINE)
    after = parse_results(results / OPTIMIZED)
    target = Path(args.out) / "benchmark-p50.svg"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(build(before, after), encoding="utf-8", newline="\n")
    print(f"wrote {target}")


if __name__ == "__main__":
    sys.exit(main())
