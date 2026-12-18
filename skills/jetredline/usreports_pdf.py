#!/usr/bin/env python3
"""Official U.S. Reports pages for one case, cut from the official print.

jetcite links two official-print sources for a U.S. Reports citation (see
lib/jetcite/sources/usreports.py):

- Library of Congress per-case scans, vols 1-578. The PDF holds the case and
  nothing else, and PDF page 1 is the case's first reporter page. The OCR
  text layer omits the printed page numbers, so pages map by position.
- supremecourt.gov bound volumes, vols 502-587. One PDF per volume (700 to
  1,200 pages), with the case somewhere in the middle after front matter of
  varying length. The volumes carry PDF page labels, but they are a locating
  hint only: where unnumbered plates (photographs, maps, figures) are bound
  into an opinion, the labels count the plates and the printed numbers do
  not, and from there to the end of the volume they disagree (vol. 580:
  label 455 is printed page 452). The printed page number in each page's
  running head is the ground truth, and this module maps by it.

This module fetches the official PDF once (cached under
~/.cache/jetredline/usreports/), finds the case's pages, and writes a small
PDF of just those pages. Two consumers:

- cite_review.py embeds the extract in its PDF.js viewer, so a pin cite opens
  on its own page with the quotation highlighted, instead of a 1,100-page
  volume opening at its front matter.
- Pass 3B checks U.S. Reports pin pages against the official text. The CLI
  prints the text of the requested reporter pages:

    usreports_pdf.py "584 U.S. 414" --pages 417,420-422

  Each page is printed under a "=== 584 U.S. 417 (extract page 4 of 21) ==="
  line.

Network failures and unrecognized layouts degrade to None and a message on
stderr. Nothing here ever stops a run.

Needs PyMuPDF (in the skill venv).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "jetredline" / "usreports"
USER_AGENT = "jetredline-cite-review/1.0 (+https://github.com/jet52/jetredline)"

#: Hosts this module fetches from. preflight.py probes them.
FETCH_HOSTS = {
    "www.supremecourt.gov": "official U.S. Reports pages for vols 579-587 "
                            "(citation review page, Pass 3B pin checks)",
    "tile.loc.gov": "official U.S. Reports pages for vols 1-578 "
                    "(citation review page, Pass 3B pin checks)",
}

# Mirrors lib/jetcite/sources/usreports.py. Kept here so this module runs
# without importing the jetcite package.
LOC_MAX_VOLUME = 578
SCOTUS_BV_MIN_VOLUME = 502
SCOTUS_BV_MAX_VOLUME = 587

#: Longest case the bound-volume walk will extract. The longest opinions in
#: the U.S. Reports run a little over 200 pages.
MAX_CASE_PAGES = 300

#: Most consecutive pages without the case's running head (plates, maps,
#: appendix figures) the walk will carry before deciding it has left the case.
MAX_UNHEADED_RUN = 30

_US_CITE_RE = re.compile(r"^\s*(\d{1,3})\s+U\.\s?S\.\s+(\d{1,4})\b")


def parse_us_cite(cite: str) -> tuple[int, int] | None:
    """(volume, first page) from '584 U.S. 414' (pin text after it is ignored)."""
    m = _US_CITE_RE.match(cite or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def official_pdf_url(volume: int, page: int) -> str | None:
    """Same choice jetcite makes: LOC per-case scan, else the bound volume."""
    if 1 <= volume <= LOC_MAX_VOLUME:
        return ("https://tile.loc.gov/storage-services/service/ll/usrep/"
                f"usrep{volume:03d}/usrep{volume:03d}{page:03d}/"
                f"usrep{volume:03d}{page:03d}.pdf")
    if SCOTUS_BV_MIN_VOLUME <= volume <= SCOTUS_BV_MAX_VOLUME:
        return ("https://www.supremecourt.gov/opinions/boundvolumes/"
                f"{volume}bv.pdf")
    return None


def is_bound_volume(url: str) -> bool:
    return "supremecourt.gov/opinions/boundvolumes/" in (url or "")


def _cache_name(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", url.rsplit("/", 1)[-1]) or "doc.pdf"


def fetch(url: str, cache_dir: Path | None = None,
          timeout: float = 120) -> Path | None:
    """The official PDF at url, from cache or downloaded into it.

    The official volumes are final, so a cached copy never goes stale. Writes
    are atomic (temp file + rename), and a response that is not a PDF is
    discarded rather than cached.
    """
    cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
    dest = cache_dir / _cache_name(url)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except Exception as e:  # noqa: BLE001 -- any failure degrades
        print(f"  Warning: could not download {url}: {e}", file=sys.stderr)
        return None
    if not data.startswith(b"%PDF"):
        print(f"  Warning: {url} did not return a PDF", file=sys.stderr)
        return None
    fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except OSError as e:
        print(f"  Warning: could not cache {url}: {e}", file=sys.stderr)
        Path(tmp).unlink(missing_ok=True)
        return None
    return dest


def clean_text(text: str) -> str:
    """Page text with print hyphenation undone and whitespace collapsed.

    The bound volumes break words with a soft hyphen (U+00AD) and a line
    break ("de\\u00ad\\nfense"); a quotation search must see "defense".
    A soft hyphen that ends the page is kept as "-": the word finishes on
    the next page, and only the marker lets find_quote rejoin it there.
    """
    text = re.sub(r"­\s*$", "-", text)
    text = re.sub(r"­\s*", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _head(doc, i: int, n: int = 160) -> str:
    return clean_text(doc[i].get_text())[:n]


_STOP_RE = re.compile(r"^(?:Reporter[’']s Note|ORDERS FOR|INDEX\b)")


class _Heads:
    """Reads a bound volume's running heads for one case."""

    def __init__(self, doc, volume: int, first: int):
        self.doc = doc
        self.first = first
        self.marker = re.compile(rf"\b{volume}\s*U\.\s*S\.\s*{first}\b")
        self.odd = re.compile(
            rf"^Cite as:\s*{volume}\s*U\.\s*S\.\s*(\d+)\s*\(\d{{4}}\)\s+(\d+)\b")
        self._cache: dict[int, str] = {}

    def head(self, i: int) -> str:
        if i not in self._cache:
            self._cache[i] = _head(self.doc, i)
        return self._cache[i]

    def other_case(self, h: str) -> bool:
        """A running cite naming a different case of this volume."""
        m = self.odd.match(h)
        return bool(m and int(m.group(1)) != self.first)

    def first_page_number(self, h: str) -> int | None:
        """Printed number on a case's opening page ('OCTOBER TERM' head)."""
        m = (re.match(r"^(\d+)\s+OCTOBER TERM\b", h)
             or re.match(r"^OCTOBER TERM, \d{4}\s+(\d+)\b", h))
        return int(m.group(1)) if m else None

    def printed(self, h: str, caption: str | None) -> int | None:
        """The printed page number in a page's running head, or None.

        Odd pages: "Cite as: 584 U. S. 414 (2018) 417 ...". Even pages:
        "420 McCOY v. LOUISIANA ...". Plates and appendix figures have no
        running head and return None.
        """
        m = self.odd.match(h)
        if m:
            return int(m.group(2))
        if caption:
            m = re.match(r"^(\d+)\s+(.*)", h)
            if m and m.group(2).startswith(caption):
                return int(m.group(1))
        return None


def _caption(h: str) -> str | None:
    """Short caption from an even page's running head.

    "420 McCOY v. LOUISIANA Opinion of the Court ..." -> "McCOY v. LOUISIANA".
    Kept through the first word after "v."; without a "v." (In re, Ex parte),
    the first two words.
    """
    m = (re.match(r"^\d+\s+(.{0,60}?\bv\.\s+\S+)", h)
         or re.match(r"^\d+\s+(\S+\s+\S+)", h))
    return m.group(1) if m else None


def _locate_in_volume(doc, volume: int,
                      first: int) -> tuple[int, int, dict[int, int]] | None:
    """Find a case in a bound volume.

    Returns (start, end, printed) -- 0-based PDF page indexes of the case's
    first and last pages, and a map from each printed page number the walk
    read to its 0-based PDF page -- or None.

    Start: the opening page ("OCTOBER TERM" head) printed with the first
    page number. The page labels say where to look; a label can be off by
    the plates bound in earlier in the volume, so the neighborhood around
    each label hit is searched, then the whole volume.

    End: walk forward until a new case opens ("OCTOBER TERM"), another
    case's running cite appears, or the volume moves on (Reporter's Note,
    ORDERS). Pages without a running head (plates, appendix figures) are
    kept: they belong to the opinion they are bound into.
    """
    hs = _Heads(doc, volume, first)
    n = doc.page_count

    def is_start(i: int) -> bool:
        if hs.first_page_number(hs.head(i)) != first:
            return False
        # A one-page case has no second page to carry the running cite.
        return i + 1 >= n or not hs.other_case(hs.head(i + 1)) or \
            bool(hs.marker.search(hs.head(i + 1)))

    start = None
    tried: set[int] = set()
    for c in doc.get_page_numbers(str(first)):
        for i in sorted(range(max(0, c - 15), min(n, c + 16)),
                        key=lambda j: abs(j - c)):
            if i in tried:
                continue
            tried.add(i)
            if is_start(i):
                start = i
                break
        if start is not None:
            break
    if start is None:
        start = next((i for i in range(n) if i not in tried and is_start(i)),
                     None)
    if start is None:
        return None

    caption = None
    for i in range(start + 1, min(start + 4, n)):
        h = hs.head(i)
        if not hs.marker.search(h):
            caption = _caption(h)
            break

    printed = {first: start}
    end = start
    last = first
    unheaded = 0
    for i in range(start + 1, min(start + MAX_CASE_PAGES, n)):
        h = hs.head(i)
        if "OCTOBER TERM" in h[:40] or _STOP_RE.match(h):
            break
        p = hs.printed(h, caption)
        # Another case's running cite ends the case -- unless its page
        # number carries on this case's sequence. The official print has
        # misprinted running cites (584 U.S. 554 at page 563 reads "Cite
        # as: 584 U. S. 544").
        if hs.other_case(h) and not (p and 0 < p - last <= 1 + unheaded):
            break
        if p is None:
            unheaded += 1
            if unheaded > MAX_UNHEADED_RUN:
                break
            continue
        unheaded = 0
        printed[p] = i
        last = p
        end = i
    # Plates after the last headed page (a final appendix of figures) are
    # the case's own when the walk stopped at a natural boundary.
    if 0 < unheaded <= MAX_UNHEADED_RUN:
        end += unheaded
    return start, end, printed


@dataclass
class CaseExtract:
    """The case's official pages, extracted to their own PDF."""

    volume: int
    first_page: int
    last_page: int
    pdf: Path                      # the extract
    source_url: str                # the official PDF it was cut from
    source_start: int              # 1-based page of first_page in source_url
    n_pages: int                   # pages in the extract
    page_map: dict[int, int] = field(default_factory=dict)
    """Printed reporter page -> 1-based extract page, for every page whose
    printed number was read (all pages of a LOC scan, by position)."""
    page_texts: dict[int, str] = field(default_factory=dict, repr=False)
    """Printed reporter page -> cleaned page text."""

    @property
    def cite(self) -> str:
        return f"{self.volume} U.S. {self.first_page}"

    def contains(self, page: int) -> bool:
        return self.first_page <= page <= self.last_page

    def extract_page(self, page: int) -> int | None:
        """1-based extract page for a printed reporter page, or None.

        A page whose running head could not be read is placed by counting
        from the nearest page below it, as long as that does not run into
        the next page that was read.
        """
        if page in self.page_map:
            return self.page_map[page]
        if not self.contains(page):
            return None
        below = max((p for p in self.page_map if p < page), default=None)
        above = min((p for p in self.page_map if p > page), default=None)
        if below is None:
            return None
        guess = self.page_map[below] + (page - below)
        limit = self.page_map[above] if above is not None else self.n_pages + 1
        return guess if guess < limit else None

    def source_page(self, page: int) -> int | None:
        """1-based page in the official source PDF for a reporter page."""
        ep = self.extract_page(page)
        return self.source_start + ep - 1 if ep else None

    def source_url_at(self, page: int | None) -> str:
        """source_url opened at a reporter page (#page= in any PDF viewer)."""
        sp = self.source_page(page) if page else None
        if sp and sp > 1:
            return f"{self.source_url}#page={sp}"
        return self.source_url


def _open_pymupdf():
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        try:
            import fitz  # older PyMuPDF
            return fitz
        except ImportError:
            return None


def build_extract(volume: int, first: int, out_pdf: Path,
                  url: str | None = None,
                  cache_dir: Path | None = None) -> CaseExtract | None:
    """Fetch the official PDF and write the case's pages to out_pdf."""
    pymupdf = _open_pymupdf()
    if pymupdf is None:
        print("  Warning: PyMuPDF not installed; no U.S. Reports extract",
              file=sys.stderr)
        return None
    url = url or official_pdf_url(volume, first)
    if not url:
        return None
    src = fetch(url, cache_dir)
    if not src:
        return None
    try:
        doc = pymupdf.open(src)
    except Exception as e:  # noqa: BLE001
        print(f"  Warning: could not open {src}: {e}", file=sys.stderr)
        return None
    with doc:
        if is_bound_volume(url):
            found = _locate_in_volume(doc, volume, first)
            if found is None:
                print(f"  Warning: {volume} U.S. {first} not found in "
                      f"{url}", file=sys.stderr)
                return None
            start, end, printed = found
            page_map = {p: i - start + 1 for p, i in printed.items()}
        else:
            # LOC per-case scan: the file is the case, page 1 = first page.
            start, end = 0, doc.page_count - 1
            page_map = {first + k: k + 1 for k in range(doc.page_count)}
        texts = {p: clean_text(doc[start + ep - 1].get_text())
                 for p, ep in page_map.items()}
        out = pymupdf.open()
        out.insert_pdf(doc, from_page=start, to_page=end)
    out_pdf = Path(out_pdf)
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    out.save(out_pdf, garbage=4, deflate=True)
    n_pages = out.page_count
    out.close()
    return CaseExtract(volume=volume, first_page=first,
                       last_page=max(page_map), pdf=out_pdf, source_url=url,
                       source_start=start + 1, n_pages=n_pages,
                       page_map=page_map, page_texts=texts)


_FOLD = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"',
                       "\u201d": '"', "\u2013": "-", "\u2014": "-",
                       "\u00a0": " "})


def fold(s: str) -> str:
    """Matching form of quoted or page text.

    Curly quotes and dashes straightened, case folded, whitespace collapsed,
    a hyphen or dash between word characters dropped (with any spacing
    around it), and "f" plus any run of i/l folded to "f": the bound volumes
    extract the fi and fl ligatures as a bare "f" ("frst", "confict"), so a
    draft's "first" can only meet the official text in this folded form.
    The citation review page's PDF viewer folds the same way (normWithMap in
    cite_review.py).
    """
    s = s.replace("\u00ad", "-").translate(_FOLD).lower()
    s = re.sub(r"(?<=\w)\s*-\s*(?=\w)", "", s)
    # Every run of i/l after an f collapses, not just one letter: "conflict"
    # and the ligature-damaged "confict" must reach the same form ("confct"),
    # whichever pair the ligature took.
    s = re.sub(r"f[il]+", "f", s)
    return re.sub(r"\s+", " ", s).strip()


def quote_segments(quote: str, min_words: int = 3) -> list[str]:
    """The searchable runs of a quotation, longest first.

    Bracketed alterations ("[s]uch") and ellipses split a quotation into
    runs that appear verbatim in the source; runs shorter than min_words
    are dropped as too common to place a quotation.
    """
    # A bracket inside a word ("[s]uch", "contemplat[es]") takes the whole
    # word with it: the altered word is not in the source as written.
    parts = re.split(r"[\w'\u2019-]*\[[^\]]*\][\w'\u2019-]*"
                     r"|\.\s?\.\s?\.|\u2026", quote or "")
    segs = []
    for part in parts:
        part = part.strip(" \t\n,;:\"'\u201c\u201d\u2018\u2019")
        if len(part.split()) >= min_words:
            segs.append(part)
    return sorted(segs, key=len, reverse=True)


def find_quote(ex: "CaseExtract", quote: str) -> list[dict]:
    """Where each searchable run of a quotation appears in the case.

    One dict per run: {"segment", "pages"} where pages lists the printed
    pages holding it -- "427-428" for a run that crosses a page break.
    """
    pages = sorted(ex.page_texts)
    folded = {p: fold(ex.page_texts[p]) for p in pages}
    out = []
    for seg in quote_segments(quote) or [quote.strip()]:
        f = fold(seg)
        hits = [str(p) for p in pages if f in folded[p]]
        if not hits:
            # Fold the joined pages, not each page: a word hyphenated across
            # the break ("de-" / "fense") only rejoins in the joined text.
            for a, b in zip(pages, pages[1:]):
                if f in fold(ex.page_texts[a] + " " + ex.page_texts[b]):
                    hits.append(f"{a}-{b}")
        out.append({"segment": seg, "pages": hits})
    return out


def _parse_pages(spec: str) -> list[int]:
    pages: list[int] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        a, _, b = part.partition("-")
        lo = int(a)
        hi = int(b) if b else lo
        if b and hi < lo:  # "420-22" shorthand
            hi = int(a[: len(a) - len(b)] + b)
        pages.extend(range(lo, hi + 1))
    return pages


def main(argv: list[str] | None = None) -> int:
    # A Windows console (cp1252) cannot encode "\u2192" and similar marks;
    # print a replacement character rather than die partway through a run.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(
        description="Print the official text of U.S. Reports pages "
                    "(Library of Congress scan or supremecourt.gov bound "
                    "volume), labeled by printed reporter page.")
    ap.add_argument("cite", help='e.g. "584 U.S. 414"')
    ap.add_argument("--pages", default="",
                    help="Reporter pages to print, e.g. 417,420-422. "
                         "Default: report the case's page range only.")
    ap.add_argument("--find", action="append", default=[], metavar="QUOTE",
                    help="Report the printed page(s) holding a quotation "
                         "(repeatable). Brackets and ellipses split it into "
                         "runs searched separately.")
    ap.add_argument("--out", help="Also write the case extract PDF here.")
    ap.add_argument("--cache-dir", help=f"Default: {CACHE_DIR}")
    ap.add_argument("--json", action="store_true",
                    help="Emit JSON instead of text.")
    args = ap.parse_args(argv)

    vf = parse_us_cite(args.cite)
    if not vf:
        print(f"Not a U.S. Reports citation: {args.cite}", file=sys.stderr)
        return 2
    volume, first = vf
    url = official_pdf_url(volume, first)
    if not url:
        print(f"No official PDF for volume {volume} (official PDFs cover "
              f"1-{SCOTUS_BV_MAX_VOLUME}); check the slip opinion.",
              file=sys.stderr)
        return 1
    cache = Path(args.cache_dir).expanduser() if args.cache_dir else None
    with tempfile.TemporaryDirectory() as td:
        out_pdf = Path(args.out) if args.out else Path(td) / "case.pdf"
        ex = build_extract(volume, first, out_pdf, url=url, cache_dir=cache)
        if not ex:
            return 1
    pages = []
    for p in _parse_pages(args.pages):
        ep = ex.extract_page(p)
        pages.append({"page": p, "in_case": ex.contains(p),
                      "extract_page": ep,
                      "text": ex.page_texts.get(p) if ep else None})
    loc = not is_bound_volume(url)
    found = [{"quote": q, "runs": find_quote(ex, q)} for q in args.find]
    if args.json:
        print(json.dumps({
            "cite": ex.cite, "first_page": ex.first_page,
            "last_page": ex.last_page, "source_url": ex.source_url,
            "source_start_page": ex.source_start, "loc_scan": loc,
            "pages": pages, "found": found}, ensure_ascii=False, indent=1))
        return 0
    print(f"{ex.cite}: pages {ex.first_page}-{ex.last_page} "
          f"({ex.n_pages} PDF pages), from {ex.source_url} starting at PDF "
          f"page {ex.source_start}")
    if loc:
        print("Note: Library of Congress scan. Pages are mapped by position "
              "(PDF page 1 = first page); its OCR text omits the printed "
              "page numbers.")
    for f in found:
        print(f"\nQuote: {f['quote']}")
        for r in f["runs"]:
            where = ", ".join(r["pages"]) or "NOT FOUND in this case"
            print(f"  {where}: {r['segment']}")
    for p in pages:
        if not p["in_case"]:
            print(f"\n=== {volume} U.S. {p['page']}: NOT IN THIS CASE "
                  f"(pp. {ex.first_page}-{ex.last_page}) ===")
        elif not p["text"]:
            print(f"\n=== {volume} U.S. {p['page']}: page not identified "
                  "(no readable running head) ===")
        else:
            print(f"\n=== {volume} U.S. {p['page']} (extract page "
                  f"{p['extract_page']} of {ex.n_pages}) ===\n{p['text']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
