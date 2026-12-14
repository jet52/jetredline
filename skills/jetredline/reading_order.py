#!/usr/bin/env python3
"""Read PDF text in the right order when poppler's layout analysis shatters a page.

``pdftotext`` without flags does not emit text in the order it is stored. It
first runs a layout analysis that groups words into blocks and "flows" and
then emits the flows. On most pages that is what you want: it untangles
columns, sidebars, and running heads.

On some pages it fails badly. A court-reporter transcript scanned and OCR'd
into an invisible text layer is the case that surfaced it: fixed-pitch type
with wide, irregular gaps between words, a line-number column, and ruled
margins. poppler reads every gap as a column gutter and turns the page into
one flow per word, so a page of testimony comes out as

    31 / THE / WITNESS: / COUNSEL: / The / it / had / ...

The words are all there, so density checks, garble checks, and bag-of-words
comparisons all pass. But phrases are gone, so a quotation search against
the page fails and a fact-check reports a real quote as "not found." The
same analysis drives text selection in poppler viewers (Papers, Evince,
Okular), which is how it was noticed: dragging across one line selects
words scattered over a dozen.

The stored order is usually fine. OCR engines write their layer line by
line, and ``pdftotext -raw`` emits it in that order. But ``-raw`` everywhere
would be wrong: on a genuine two-column, born-digital page the stored order
can interleave the columns, which is the problem the layout analysis
exists to solve. So the choice is made per page.

Detection
---------
``pdftotext -bbox-layout`` reports poppler's own segmentation. A page whose
flow count is more than half its word count has been shattered: a normal
page has a handful of flows for hundreds of words. Calibrated on a 185-page
agency record: the 66 transcript pages scored 0.93-0.95 flows per word;
orders, briefs, letters, and cost tables scored at most 0.50 and almost all
under 0.30; four appellate briefs scored under 0.05 on every page. A
words-per-line rule was tried and rejected: it flagged some 270 table pages
where poppler's column-wise reading is legitimate.

Pages with fewer than ``MIN_WORDS`` words are never flagged. A stamp or a
signature block has many flows per word, and its order does not matter.

Library use::

    from reading_order import read_pages

    got = read_pages(Path("record.pdf"))
    if got is not None:
        pages, reordered = got   # pages: list[str]; reordered: 1-indexed

Canonical copy: jetredline ``skills/jetredline/reading_order.py``. jetmemo
and jetchron vendor it beside ``extract_text.py``.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

__version__ = "1.0.0"

#: A page is shattered when flows / words exceeds this.
FLOW_RATIO_MAX = 0.5

#: Pages with fewer words than this are never flagged.
MIN_WORDS = 20

_PAGE_RE = re.compile(r"<page\b")
_FLOW_RE = re.compile(r"<flow>")
_WORD_RE = re.compile(r"<word\b")


def _pdftotext_bin() -> str | None:
    return shutil.which("pdftotext")


def _run(args: list[str], timeout: int) -> str | None:
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", errors="replace")


def _range_args(first: int | None, last: int | None) -> list[str]:
    args = []
    if first:
        args += ["-f", str(first)]
    if last:
        args += ["-l", str(last)]
    return args


def split_pages(text: str) -> list[str]:
    """Split pdftotext output into pages.

    pdftotext ends every page, the last included, with a form feed, so a
    split leaves one empty piece after the last page. Only that piece is
    dropped: an empty page inside the document keeps its slot, or every
    page number after it would be off by one.
    """
    pages = text.split("\f")
    if text.endswith("\f"):
        pages.pop()
    return pages


def pdftotext_pages(pdf: Path, first: int | None = None,
                    last: int | None = None, raw: bool = False,
                    timeout: int = 300) -> list[str] | None:
    """Per-page text from one pdftotext call, or None if it could not run."""
    exe = _pdftotext_bin()
    if not exe:
        return None
    args = [exe] + (["-raw"] if raw else []) + _range_args(first, last)
    out = _run(args + [str(pdf), "-"], timeout)
    return None if out is None else split_pages(out)


def flow_stats_from_bbox(html: str) -> list[tuple[int, int]]:
    """(flows, words) for each page of ``pdftotext -bbox-layout`` output."""
    chunks = _PAGE_RE.split(html)[1:]
    return [(len(_FLOW_RE.findall(c)), len(_WORD_RE.findall(c)))
            for c in chunks]


def is_fragmented(flows: int, words: int, min_words: int = MIN_WORDS,
                  max_ratio: float = FLOW_RATIO_MAX) -> bool:
    """True when poppler has shattered a page of ``words`` into ``flows``."""
    return words >= min_words and flows / words > max_ratio


def page_flow_stats(pdf: Path, first: int | None = None,
                    last: int | None = None,
                    timeout: int = 300) -> list[tuple[int, int]] | None:
    """poppler's (flows, words) per page, or None if it could not run."""
    exe = _pdftotext_bin()
    if not exe:
        return None
    out = _run([exe, "-bbox-layout"] + _range_args(first, last)
               + [str(pdf), "-"], timeout)
    return None if out is None else flow_stats_from_bbox(out)


def fragmented_pages(pdf: Path, first: int | None = None,
                     last: int | None = None,
                     timeout: int = 300) -> list[int] | None:
    """1-indexed numbers of the pages poppler shatters, or None."""
    stats = page_flow_stats(pdf, first, last, timeout)
    if stats is None:
        return None
    start = first or 1
    return [start + i for i, (f, w) in enumerate(stats) if is_fragmented(f, w)]


def merge_pages(layout: list[str], raw: list[str],
                flagged: list[int], start: int = 1) -> tuple[list[str], list[int]]:
    """``layout`` with each flagged page replaced by its ``raw`` text.

    ``flagged`` holds absolute page numbers; ``start`` is the page number of
    ``layout[0]`` and ``raw[0]``. Returns (pages, the page numbers replaced).
    A flagged page outside either list is left alone, not guessed at.
    """
    pages = list(layout)
    done = []
    for p in flagged:
        i = p - start
        if 0 <= i < len(pages) and i < len(raw):
            pages[i] = raw[i]
            done.append(p)
    return pages, done


def read_pages(pdf: Path, first: int | None = None, last: int | None = None,
               timeout: int = 300) -> tuple[list[str], list[int]] | None:
    """Per-page text, in stored order on the pages poppler shatters.

    Returns ``(pages, reordered)``, where ``pages`` covers ``first``..``last``
    (the whole document by default) and ``reordered`` lists the 1-indexed
    pages taken from ``pdftotext -raw``. Returns None only if pdftotext
    itself could not run. If the layout check fails or its page count does
    not line up with the text, the text is returned unchanged with
    ``reordered`` empty: never worse than plain pdftotext.
    """
    layout = pdftotext_pages(pdf, first, last, timeout=timeout)
    if layout is None:
        return None
    stats = page_flow_stats(pdf, first, last, timeout)
    if stats is None or len(stats) != len(layout):
        return layout, []
    start = first or 1
    flagged = [start + i for i, (f, w) in enumerate(stats)
               if is_fragmented(f, w)]
    if not flagged:
        return layout, []
    lo, hi = min(flagged), max(flagged)
    raw = pdftotext_pages(pdf, lo, hi, raw=True, timeout=timeout)
    if raw is None or len(raw) != hi - lo + 1:
        return layout, []
    # Re-base the raw pages onto the layout list's numbering.
    raw_full = [""] * (lo - start) + raw
    return merge_pages(layout, raw_full, flagged, start)


def page_ranges(pages: list[int]) -> str:
    """'3, 7-9, 12' for [3, 7, 8, 9, 12]."""
    out = []
    for p in sorted(set(pages)):
        if out and p == out[-1][1] + 1:
            out[-1][1] = p
        else:
            out.append([p, p])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Report pages that poppler's layout analysis shatters")
    ap.add_argument("pdfs", nargs="+", type=Path)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not _pdftotext_bin():
        print("pdftotext (poppler) not found", file=sys.stderr)
        return 2
    report = []
    for pdf in args.pdfs:
        stats = page_flow_stats(pdf)
        if stats is None:
            report.append({"pdf": str(pdf), "error": "pdftotext failed"})
            continue
        flagged = [i + 1 for i, (f, w) in enumerate(stats)
                   if is_fragmented(f, w)]
        report.append({"pdf": str(pdf), "pages": len(stats),
                       "fragmented": flagged})
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for r in report:
            name = Path(r["pdf"]).name
            if "error" in r:
                print(f"ERROR       {name}: {r['error']}")
            elif r["fragmented"]:
                print(f"FRAGMENTED  {name}: {len(r['fragmented'])} of "
                      f"{r['pages']} pages ({page_ranges(r['fragmented'])}); "
                      f"read these with pdftotext -raw")
            else:
                print(f"OK          {name}: {r['pages']} pages")
    return 1 if any("error" in r for r in report) else 0


if __name__ == "__main__":
    sys.exit(main())
