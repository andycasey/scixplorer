"""Draw the picture of the ``scix`` results browser that the README shows.

Runs a real search (so it needs an API token), presses a few keys, and writes
what the browser would put on a terminal as an SVG image. Run it after changing
how the browser looks::

    uv run python scripts/screenshot.py                       # docs/static/scix.svg
    uv run python scripts/screenshot.py "exoplanets 2024" out.svg --keys "down, ,up"

Every word is placed at its own column, so the picture lines up whichever
monospaced font the reader's browser has.
"""

from __future__ import annotations

import argparse
import re
import sys
from html import escape
from pathlib import Path

from scixplorer.cli.output import Style, width_of
from scixplorer.cli.session import Session
from scixplorer.cli.tui import Browser

ROOT = Path(__file__).parent.parent

#: The size of a character cell, the space around the screen and the height of the title bar, in pixels.
CELL, LINE, MARGIN, BAR = 8.4, 20, 16, 34

BACKGROUND, TEXT, DIM, ACCENT, WARN = "#1b1d23", "#d7dae0", "#7f8794", "#56c8d8", "#e5c07b"

_STYLE = re.compile(r"\x1b\[([0-9;]*)m")
_WORD = re.compile(r"\S+")


def _runs(line: str) -> list[tuple[str, frozenset[str]]]:
    """``line`` as pieces of text, each with the styles (ANSI codes) it is written in."""
    runs: list[tuple[str, frozenset[str]]] = []
    codes: frozenset[str] = frozenset()
    position = 0
    for match in _STYLE.finditer(line):
        if match.start() > position:
            runs.append((line[position : match.start()], codes))
        codes = frozenset() if match[1] in ("", "0") else codes | {match[1]}
        position = match.end()
    if position < len(line):
        runs.append((line[position:], codes))
    return runs


def _row(line: str, y: float) -> list[str]:
    """The SVG elements of one line of the screen, whose text sits on the baseline ``y``."""
    elements: list[str] = []
    column = 0
    for text, codes in _runs(line):
        fill = BACKGROUND if "7" in codes else ACCENT if "36" in codes else WARN if "33" in codes else TEXT
        fill = DIM if "2" in codes else fill
        weight = ' font-weight="bold"' if "1" in codes else ""
        if "7" in codes:
            elements.append(
                f'<rect x="{MARGIN + column * CELL:.1f}" y="{y - 14:.1f}" '
                f'width="{width_of(text) * CELL:.1f}" height="{LINE}" fill="{TEXT}"/>'
            )
        for word in _WORD.finditer(text):
            x = MARGIN + (column + width_of(text[: word.start()])) * CELL
            length = width_of(word[0]) * CELL
            if set(word[0]) == {"─"}:
                elements.append(
                    f'<line x1="{x:.1f}" y1="{y - 4.5:.1f}" x2="{x + length:.1f}" y2="{y - 4.5:.1f}" stroke="{fill}"/>'
                )
            else:
                elements.append(
                    f'<text x="{x:.1f}" y="{y:.1f}" textLength="{length:.1f}" fill="{fill}"{weight}>'
                    f"{escape(word[0])}</text>"
                )
        column += width_of(text)
    return elements


def svg(lines: list[str], width: int, title: str) -> str:
    """A picture of a terminal window ``width`` columns wide that shows ``lines``."""
    across = 2 * MARGIN + width * CELL
    down = BAR + len(lines) * LINE + MARGIN
    elements = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {across:.0f} {down:.0f}" '
        f'width="{across:.0f}" height="{down:.0f}" font-size="14" lengthAdjust="spacing" '
        """font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, 'DejaVu Sans Mono', monospace">""",
        f'<rect width="{across:.0f}" height="{down:.0f}" rx="9" fill="{BACKGROUND}"/>',
        *(f'<circle cx="{MARGIN + 6 + 20 * n}" cy="17" r="6" fill="{c}"/>' for n, c in enumerate(("#ff5f57", "#febc2e", "#28c840"))),
        f'<text x="{across / 2:.0f}" y="22" text-anchor="middle" fill="{DIM}">{escape(title)}</text>',
    ]
    for number, line in enumerate(lines):
        elements.extend(_row(line, BAR + number * LINE + 14))
    return "\n".join([*elements, "</svg>"]) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("search", nargs="?", default="Kewley 2019", help="what to search for (default: %(default)s)")
    parser.add_argument("path", nargs="?", type=Path, default=ROOT / "docs" / "static" / "scix.svg", help="where to write the picture")
    parser.add_argument("--keys", default="down,down, ,down, ,up,up,up,up", help="the keys to press, separated by commas (default: mark two documents)")
    parser.add_argument("--size", default="118x22", help="the columns and rows of the terminal (default: %(default)s)")
    args = parser.parse_args(argv)

    width, height = (int(number) for number in args.size.split("x"))
    browser = Browser(Session(), style=Style(True))
    if not browser.search(args.search):
        print(browser.message, file=sys.stderr)
        return 2
    for key in args.keys.split(","):
        browser.key(key)
    args.path.parent.mkdir(parents=True, exist_ok=True)
    args.path.write_text(svg(browser.render(width, height), width, f"scix {args.search}"), encoding="utf-8")
    print(f"wrote {args.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
