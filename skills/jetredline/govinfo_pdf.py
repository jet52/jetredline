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
stops a run. Needs PyMuPDF (in the skill venv) for Public Law section pins;
the other forms need only the download.
"""

from __future__ import annotations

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
        """
        rx = re.compile(rf"(?<![A-Za-z])SEC\.\s+{re.escape(section)}\.")
        for i, text in enumerate(self.page_texts, 1):
            if rx.search(text):
                return i
        return None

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
                if kind == "plaw":
                    doc.page_texts = [p.get_text() for p in d]
        except Exception as e:  # noqa: BLE001
            print(f"  Warning: could not open {path}: {e}", file=sys.stderr)
    return doc
