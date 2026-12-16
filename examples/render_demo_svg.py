"""
render_demo_svg.py - draw the offline demo's output as a terminal window.

Runs examples/demo.py in-process, captures what it prints, and writes
docs/demo.svg, the image at the top of the README. Nothing in the SVG is
typed by hand, so it cannot drift from the demo; tests/test_demo.py
checks that the committed file matches a fresh render.

    python examples/render_demo_svg.py            # rewrite docs/demo.svg
    python examples/render_demo_svg.py --check    # exit 1 if it is stale
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "demo.svg"
COMMAND = "python examples/demo.py"

FONT = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace"
SIZE = 13  # font size, px
CHAR = 7.8  # width of one character cell at SIZE, px (0.6em)
LINE = 19  # line height, px
PAD = 18
BAR = 30  # title bar height

BG, BAR_BG, FG, DIM = "#0d1117", "#161b22", "#c9d1d9", "#8b949e"
PROMPT, HEAD, OK, WARN = "#3fb950", "#79c0ff", "#3fb950", "#d29922"


def demo_output() -> str:
    spec = importlib.util.spec_from_file_location("demo", ROOT / "examples" / "demo.py")
    assert spec and spec.loader
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    with redirect_stdout(io.StringIO()) as out:
        status = demo.main()
    if status != 0:
        raise SystemExit(f"demo exited {status}")
    return out.getvalue().rstrip("\n")


def _styles(text: str) -> list[str | None]:
    """A colour per character (None: default), for a little structure."""
    if text[:1].isdigit():  # "1. First run: ..."
        return [HEAD] * len(text)
    colours: list[str | None] = [None] * len(text)
    for word, colour in (("exit 0", OK), ("exit 4", WARN), ("$ ", PROMPT)):
        at = text.find(word)
        while at != -1:
            colours[at : at + len(word.rstrip())] = [colour] * len(word.rstrip())
            at = text.find(word, at + 1)
    return colours


def _line(text: str, y: int) -> str:
    """One line on a fixed character grid.

    Every glyph gets its own x position, so the layout does not depend on
    which monospace font the viewer has: a wider or narrower font cannot
    push text past the edge or shift columns.
    """
    colours = _styles(text)
    bold = ' font-weight="bold"' if text[:1].isdigit() else ""
    spans, i = [], 0
    while i < len(text):
        j = i
        while j < len(text) and colours[j] == colours[i]:
            j += 1
        xs = " ".join(f"{PAD + k * CHAR:g}" for k in range(i, j))
        fill = f' fill="{colours[i]}"' if colours[i] else ""
        spans.append(f'<tspan x="{xs}"{fill}>{escape(text[i:j])}</tspan>')
        i = j
    return f'<text y="{y}"{bold} xml:space="preserve">{"".join(spans)}</text>'


def render(output: str) -> str:
    lines = ["$ " + COMMAND, "", *output.split("\n")]
    longest = max(len(s) for s in lines)
    width = round(PAD * 2 + longest * CHAR)
    height = BAR + PAD + LINE * len(lines) + PAD - LINE // 2
    rows = [
        _line(text, BAR + PAD + SIZE + i * LINE) for i, text in enumerate(lines) if text.strip()
    ]
    dots = "".join(
        f'<circle cx="{18 + 20 * i}" cy="{BAR // 2}" r="6" fill="{c}"/>'
        for i, c in enumerate(("#ff5f56", "#ffbd2e", "#27c93f"))
    )
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img" '
            f'aria-labelledby="title">',
            f"<title id=\"title\">Output of '{COMMAND}': three runs of the real pipeline "
            "against an in-memory Google Drive</title>",
            f'<rect width="{width}" height="{height}" rx="8" fill="{BG}"/>',
            f'<path d="M0 8a8 8 0 0 1 8-8h{width - 16}a8 8 0 0 1 8 8v{BAR - 8}H0z" '
            f'fill="{BAR_BG}"/>',
            dots,
            f'<text x="{width / 2:.0f}" y="{BAR // 2 + 4}" text-anchor="middle" '
            f'font-family="{FONT}" font-size="12" fill="{DIM}">offline demo</text>',
            f'<g font-family="{FONT}" font-size="{SIZE}" fill="{FG}">',
            *rows,
            "</g>",
            "</svg>",
            "",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render the demo output as docs/demo.svg.")
    parser.add_argument("--check", action="store_true", help="exit 1 if docs/demo.svg is stale")
    args = parser.parse_args(argv)
    svg = render(demo_output())
    if args.check:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != svg:
            print(f"{OUT.relative_to(ROOT)} is stale; run python examples/render_demo_svg.py")
            return 1
        print(f"{OUT.relative_to(ROOT)} is up to date")
        return 0
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(svg, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(svg.encode())} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
