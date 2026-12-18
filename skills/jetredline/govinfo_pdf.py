#!/usr/bin/env python3
"""Official govinfo.gov PDFs for federal session laws and the Federal Register.

jetcite links three citation forms through govinfo's link service
(lib/jetcite/sources/govinfo.py):

- Public and Private Laws, ``/link/plaw/{congress}/{public|private}/{n}``
  (104th Congress on). The PDF is the law; a section pin ("§ 1501") is found
  by its "SEC. 1501." heading.
- Statutes at Large, ``/link/statute/{volume}/{page}``.
- Federal Register, ``/link/fr/{volume}/{page}``.

govinfo forbids framing (X-Frame-Options: SAMEORIGIN, frame-ancestors 'self')
and sends no CORS header, so the citation review page can neither iframe
these PDFs nor load them into its PDF.js viewer from the browser. This module
downloads the PDF at build time (cached under ~/.cache/jetredline/govinfo/)
so cite_review.py can embed it in the viewer, opened at the cited page.

The link service redirects to the package holding the cited page, with
``#page=N`` for that page's place in it (``/statute/124/242`` ->
``STATUTE-124-Pg119.pdf#page=124``). For the Statutes at Large and a
per-document Federal Register PDF the printed pages run consecutively, so
any pin page in the same document is ``N + (pin - cited page)``.

One form cannot be paged: the Federal Register before the mid-1990s is
published as whole daily issues (``FR-1979-10-31.pdf``, up to ~100 MB), and
the link service opens every page of an issue at its first page. Those are
recognized and left as a plain link (whole_issue), never downloaded.

Network failures degrade to None and a message on stderr. Nothing here ever
stops a run. Needs PyMuPDF (in the skill venv) for page text and Public Law
section pins; embedding alone needs only the download.

Pass 3B checks pins and quotations against the official text with the CLI:

    govinfo_pdf.py "124 Stat. 119" --pages 242,244 --find "<quotation>"
    govinfo_pdf.py "81 Fed. Reg. 31,376" --pages 31380 --find "<quotation>"
    govinfo_pdf.py "Pub. L. No. 111-148" --sections 1501 --find "<quotation>"

Pages print under "=== 124 Stat. 242 (PDF page 124 of 906) ===" lines; a
section prints from its "SEC. N." heading to the next one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "jetredline" / "govinfo"
USER_AGENT = "jetredline-cite-review/1.0 (+https://github.com/jet52/jetredline)"

#: Largest PDF this module downloads to embed. The largest per-document
#: packages seen run to ~9 MB (Statutes at Large chunks of the 1890s-1960s);
#: a base64 copy of anything bigger makes the review page unwieldy.
MAX_EMBED_BYTES = 20 * 1024 * 1024

_LINK_RE = re.compile(
    r"^https://www\.govinfo\.gov/link/(plaw|statute|fr)/([^?#]+)")
# Pre-1990s Federal Register: one PDF per daily issue, no document number.
_WHOLE_ISSUE_RE = re.compile(r"/FR-\d{4}-\d{2}-\d{2}\.pdf$")


# Citation forms the CLI takes, mapped to jetcite's link-service URLs.
_CITE_STAT_RE = re.compile(r"^\s*(\d{1,3})\s+Stat\.?\s*(\d+)\b")
_CITE_FR_RE = re.compile(
    r"^\s*(\d{1,3})\s+(?:Fed\.\s?Reg\.|FR|F\.\s?R\.)\s*(\d{1,3}(?:,\d{3})+|\d+)")
_CITE_PLAW_RE = re.compile(
    r"^\s*(Pub|Priv)[a-z]*\.?\s*L(?:aw)?\.?\s*(?:No\.?\s*)?(\d{1,3})\s*[-\u2011\u2013\u2014]\s*(\d+)",
    re.IGNORECASE)


def cite_link(cite: str) -> str | None:
    """The govinfo link-service URL for a Stat., Fed. Reg., or Pub. L. cite."""
    base = "https://www.govinfo.gov/link"
    if m := _CITE_STAT_RE.match(cite or ""):
        return f"{base}/statute/{int(m.group(1))}/{int(m.group(2))}?link-type=pdf"
    if m := _CITE_FR_RE.match(cite or ""):
        page = int(m.group(2).replace(",", ""))
        return f"{base}/fr/{int(m.group(1))}/{page}?link-type=pdf"
    if m := _CITE_PLAW_RE.match(cite or ""):
        kind = "private" if m.group(1).lower() == "priv" else "public"
        return f"{base}/plaw/{int(m.group(2))}/{kind}/{int(m.group(3))}?link-type=pdf"
    return None


def pdf_link(url: str | None) -> str | None:
    """The PDF form of a govinfo link-service URL jetcite generated, or None
    for any other URL. (A Public Law's primary link is its HTML form.)"""
    m = _LINK_RE.match(url or "")
    if not m:
        return None
    return f"https://www.govinfo.gov/link/{m.group(1)}/{m.group(2)}?link-type=pdf"


def link_kind(url: str | None) -> str | None:
    """'plaw', 'statute', or 'fr' for a govinfo link-service URL, else None."""
    m = _LINK_RE.match(url or "")
    return m.group(1) if m else None


def first_page(url: str) -> int | None:
    """The cited first page of a Stat. or Fed. Reg. link (None for plaw)."""
    m = _LINK_RE.match(url or "")
    if not m or m.group(1) == "plaw":
        return None
    parts = m.group(2).split("/")
    return int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else None


def parse_page(s: str | None) -> int | None:
    """The first page of a pinpoint: "at 31,380" / "31,380-82" -> 31380."""
    m = re.search(r"\d{1,3}(?:,\d{3})+|\d+", s or "")
    return int(m.group(0).replace(",", "")) if m else None


def parse_section(s: str | None) -> str | None:
    """The section number of a "§ 1501(b)" pinpoint -> "1501"."""
    m = re.search(r"§+\s*(\d+[A-Za-z]?)", s or "")
    return m.group(1) if m else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve(link: str, timeout: float = 30) -> tuple[str, int] | None:
    """(content PDF URL, 1-based page) the link service redirects to."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(link, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(req, timeout=timeout):
            print(f"  Warning: {link} did not redirect", file=sys.stderr)
            return None
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        if not location:
            print(f"  Warning: govinfo has nothing at {link} (HTTP {e.code})",
                  file=sys.stderr)
            return None
    except Exception as e:  # noqa: BLE001 -- any failure degrades
        print(f"  Warning: could not resolve {link}: {e}", file=sys.stderr)
        return None
    base, _, frag = location.partition("#")
    m = re.match(r"page=(\d+)", frag)
    return base, int(m.group(1)) if m else 1


def _cache_name(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", url.rsplit("/", 1)[-1]) or "doc.pdf"


def fetch(url: str, cache_dir: Path | None = None, timeout: float = 120,
          max_bytes: int = MAX_EMBED_BYTES) -> Path | None:
    """The PDF at url, from cache or downloaded into it (atomic, PDFs only).

    Published packages do not change, so a cached copy never goes stale.
    """
    cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
    dest = cache_dir / _cache_name(url)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            size = int(resp.headers.get("Content-Length") or 0)
            if size > max_bytes:
                print(f"  Warning: {url} is {size // 1048576} MB; "
                      "too large to embed", file=sys.stderr)
                return None
            data = resp.read(max_bytes + 1)
    except Exception as e:  # noqa: BLE001
        print(f"  Warning: could not download {url}: {e}", file=sys.stderr)
        return None
    if len(data) > max_bytes:
        print(f"  Warning: {url} is too large to embed", file=sys.stderr)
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


# A Public Law's own section heading, "SEC. 1501.". Headings that open with
# a quotation mark are text the law inserts into another code -- the ACA's
# "\u2018\u2018SEC. 5000A." (GPO opens quotations with two left single quotes) is
# Internal Revenue Code text inside \u00a7 1501 -- so they neither start nor end
# one of this law's sections.
_SEC_LEAD = "(?<![A-Za-z\"'\u2018\u2019\u201c\u201d])"


def _sec_re(section: str, literal: bool = True) -> re.Pattern:
    num = re.escape(section) if literal else section
    return re.compile(_SEC_LEAD + r"SEC\.\s+" + num + r"\.")


@dataclass
class GovDoc:
    """One cited govinfo document and where its pages sit in the PDF."""

    kind: str                      # "plaw", "statute", or "fr"
    source_url: str                # the content PDF (no fragment)
    start: int                     # 1-based PDF page of the cited first page
    first_page: int | None = None  # printed first page (Stat., Fed. Reg.)
    n_pages: int | None = None     # pages in the PDF, when it was opened
    pdf: Path | None = None        # the downloaded PDF; None = link only
    whole_issue: bool = False      # pre-1990s Fed. Reg. daily issue
    page_texts: list[str] = field(default_factory=list, repr=False)

    @property
    def last_page(self) -> int | None:
        """Last printed page the PDF holds (Stat., Fed. Reg.)."""
        if self.first_page is None or self.n_pages is None:
            return None
        return self.first_page + (self.n_pages - self.start)

    def pdf_page(self, page: int) -> int | None:
        """1-based PDF page of a printed page, or None if it is not here."""
        if self.first_page is None or self.whole_issue:
            return None
        n = self.start + (page - self.first_page)
        if n < 1 or (self.n_pages is not None and n > self.n_pages):
            return None
        return n

    def section_page(self, section: str) -> int | None:
        """1-based PDF page of a Public Law's "SEC. N." heading.

        The table of contents lists sections as "Sec. 1501." in mixed case;
        the headings themselves are capitalized, so a case-sensitive match
        skips the contents. A law with a single section has no "SEC." line.
        A quoted heading is amendment text, not this law's section.
        """
        rx = _sec_re(section)
        for i, text in enumerate(self.page_texts, 1):
            if rx.search(text):
                return i
        return None

    def printed_page(self, pdf_page: int) -> int | None:
        """Printed page of a 1-based PDF page (Stat., Fed. Reg.)."""
        if self.first_page is None or self.whole_issue:
            return None
        return self.first_page + (pdf_page - self.start)

    def section_text(self, section: str) -> tuple[str, int, int] | None:
        """(text, first PDF page, last PDF page) of a Public Law section:
        from its "SEC. N." heading to the next section heading."""
        first = self.section_page(section)
        if first is None:
            return None
        head = _sec_re(section)
        nxt = _sec_re(r"\d+[A-Za-z]?", literal=False)
        out, last = [], first
        for i in range(first, len(self.page_texts) + 1):
            text = self.page_texts[i - 1]
            if i == first:
                text = text[head.search(text).start():]
                m = nxt.search(text, 4)
            else:
                m = nxt.search(text)
            if m:
                out.append(text[:m.start()])
                last = i
                break
            out.append(text)
            last = i
        return "\n".join(out).strip(), first, last

    def url_at(self, pdf_page: int | None) -> str:
        """source_url opened at a PDF page (#page= in any PDF viewer)."""
        if pdf_page and pdf_page > 1:
            return f"{self.source_url}#page={pdf_page}"
        return self.source_url


def build(link_url: str, cache_dir: Path | None = None,
          download: bool = True) -> GovDoc | None:
    """Resolve a jetcite govinfo link and (unless whole_issue) download it."""
    kind = link_kind(link_url)
    link = pdf_link(link_url)
    if not kind or not link:
        return None
    hit = resolve(link)
    if not hit:
        return None
    source_url, start = hit
    doc = GovDoc(kind=kind, source_url=source_url, start=start,
                 first_page=first_page(link_url))
    if kind == "fr" and _WHOLE_ISSUE_RE.search(source_url):
        doc.whole_issue = True
        return doc
    if not download:
        return doc
    path = fetch(source_url, cache_dir)
    if not path:
        return doc
    doc.pdf = path
    pymupdf = _open_pymupdf()
    if pymupdf is not None:
        try:
            with pymupdf.open(path) as d:
                doc.n_pages = d.page_count
                doc.page_texts = [p.get_text() for p in d]
        except Exception as e:  # noqa: BLE001
            print(f"  Warning: could not open {path}: {e}", file=sys.stderr)
    return doc


def find_quote(doc: GovDoc, quote: str) -> list[dict]:
    """Where each searchable run of a quotation appears in the document.

    One dict per run: {"segment", "pages"}, pages as printed ("242") for
    Stat. and Fed. Reg., as PDF pages ("PDF p. 124") for a Public Law, and
    "a-b" for a run that crosses a page break. Folding (curly quotes,
    dashes, line-end hyphens, fi/fl ligatures) matches usreports_pdf.
    """
    from usreports_pdf import clean_text, fold, quote_segments

    def label(i: int) -> str:
        p = doc.printed_page(i)
        return str(p) if p is not None else f"PDF p. {i}"
    cleaned = [clean_text(t) for t in doc.page_texts]
    folded = [fold(t) for t in cleaned]
    out = []
    for seg in quote_segments(quote) or [quote.strip()]:
        f = fold(seg)
        hits = [label(i) for i, t in enumerate(folded, 1) if f in t]
        if not hits:
            # Fold the joined pages, not each page: a word hyphenated across
            # the break ("be-" / "ginning") only rejoins in the joined text.
            for i in range(1, len(cleaned)):
                if f in fold(cleaned[i - 1] + " " + cleaned[i]):
                    hits.append(f"{label(i)}-{label(i + 1)}")
        out.append({"segment": seg, "pages": hits})
    return out


def _parse_pages(spec: str) -> list[int]:
    from usreports_pdf import _parse_pages as parse
    return parse(spec)


def main(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(
        description="Print the official govinfo.gov text of Statutes at "
                    "Large or Federal Register pages, or Public Law "
                    "sections, and place quotations in it.")
    ap.add_argument("cite", help='e.g. "124 Stat. 119", "81 Fed. Reg. 31,376",'
                                 ' "Pub. L. No. 111-148"')
    ap.add_argument("--pages", default="",
                    help="Printed pages to print (Stat., Fed. Reg.), e.g. "
                         "242,244-46. Write Federal Register pages without "
                         "thousands commas: 31380.")
    ap.add_argument("--sections", default="",
                    help="Public Law sections to print, e.g. 1501,1502.")
    ap.add_argument("--find", action="append", default=[], metavar="QUOTE",
                    help="Report the page(s) holding a quotation "
                         "(repeatable). Brackets and ellipses split it into "
                         "runs searched separately.")
    ap.add_argument("--cache-dir", help=f"Default: {CACHE_DIR}")
    ap.add_argument("--json", action="store_true",
                    help="Emit JSON instead of text.")
    args = ap.parse_args(argv)

    link = cite_link(args.cite)
    if not link:
        print(f"Not a Stat., Fed. Reg., or Pub. L. citation: {args.cite}",
              file=sys.stderr)
        return 2
    if link_kind(link) == "plaw" and int(link.split("/")[5]) < 104:
        print("govinfo publishes Public Laws from the 104th Congress (1995); "
              "read the law in the Statutes at Large instead.", file=sys.stderr)
        return 1
    cache = Path(args.cache_dir).expanduser() if args.cache_dir else None
    doc = build(link, cache_dir=cache)
    if not doc:
        return 1
    if doc.whole_issue:
        print(f"{args.cite}: govinfo publishes this volume of the Federal "
              f"Register as whole daily issues ({doc.source_url}) and cannot "
              "page one; not downloaded. The pin and any quotation are "
              "unconfirmed against the official text.", file=sys.stderr)
        return 1
    if not doc.page_texts:
        print(f"Could not read the text of {doc.source_url} (needs PyMuPDF "
              "and a successful download).", file=sys.stderr)
        return 1
    n = len(doc.page_texts)
    pages = []
    for p in _parse_pages(args.pages):
        ep = doc.pdf_page(p)
        pages.append({"page": p, "pdf_page": ep,
                      "text": doc.page_texts[ep - 1] if ep else None})
    sections = []
    for sec in [x.strip() for x in args.sections.split(",") if x.strip()]:
        st = doc.section_text(sec)
        sections.append({"section": sec, "text": st[0] if st else None,
                         "pdf_pages": [st[1], st[2]] if st else None})
    found = [{"quote": q, "runs": find_quote(doc, q)} for q in args.find]
    if args.json:
        print(json.dumps({
            "cite": args.cite, "source_url": doc.source_url, "kind": doc.kind,
            "first_page": doc.first_page, "last_page": doc.last_page,
            "pdf_pages": n, "pages": pages, "sections": sections,
            "found": found}, ensure_ascii=False, indent=1))
        return 0
    span = (f"pages {doc.first_page}-{doc.last_page}, "
            if doc.first_page is not None and doc.last_page else "")
    print(f"{args.cite}: {span}{n} PDF pages, from {doc.source_url}")
    vol = args.cite.split()[0]
    series = {"statute": "Stat.", "fr": "Fed. Reg."}.get(doc.kind, "")
    for f in found:
        print(f"\nQuote: {f['quote']}")
        for r in f["runs"]:
            where = ", ".join(r["pages"]) or "NOT FOUND in this document"
            print(f"  {where}: {r['segment']}")
    for p in pages:
        if not p["pdf_page"]:
            print(f"\n=== {vol} {series} {p['page']}: NOT IN THIS DOCUMENT "
                  f"(pp. {doc.first_page}-{doc.last_page}) ===")
        else:
            print(f"\n=== {vol} {series} {p['page']} (PDF page "
                  f"{p['pdf_page']} of {n}) ===\n{p['text'].strip()}")
    for sec in sections:
        if not sec["text"]:
            print(f"\n=== \u00a7 {sec['section']}: NOT FOUND (no "
                  f"\"SEC. {sec['section']}.\" heading) ===")
        else:
            a, b = sec["pdf_pages"]
            where = f"PDF page {a}" if a == b else f"PDF pages {a}-{b}"
            print(f"\n=== \u00a7 {sec['section']} ({where} of {n}) ===\n"
                  f"{sec['text']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
